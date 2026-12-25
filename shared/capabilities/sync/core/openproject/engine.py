"""OpenProject work-package synchronization boundary."""

from typing import Any, Callable

from shared.core import BitableTablePort, EventPublisher, OpenProjectWorkPackageCollectionPort
from shared.schemas.event import Event, EventTypes
from shared.utils.logger import get_logger

from ..domain.sync_operation import SyncOperation, SyncOperationStatus, SyncSide
from ..domain.sync_values import SyncProjectionPolicy, WorkPackageData
from ..locking import acquire_sync_lock
from ..mapper import data_mapper
from ..sync_ports import OpenProjectSyncStore, SyncLockStore

logger = get_logger("sync_capability.openproject")
MAX_ROW_ERRORS = 10


class OpenProjectSyncEngine:
    """Synchronize OpenProject work packages into downstream projections."""

    def __init__(
        self,
        sync_store: OpenProjectSyncStore,
        lock_store: SyncLockStore,
        op_client: OpenProjectWorkPackageCollectionPort,
        bitable: BitableTablePort,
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
        staged_events: list[Event] = []
        async with self._sync_store.transaction() as store:
            log = await store.create_log("op_to_feishu", "started")
            op = SyncOperation(operation_id=str(log.id), side=SyncSide.OPENPROJECT)
            op.transition_to(SyncOperationStatus.RUNNING)
            try:
                work_packages = await self._op.get_all_work_packages(project_id=project_id)
            except Exception as exc:
                error = "openproject_read_failed"
                logger.error(error, error_type=type(exc).__name__)
                op.transition_to(SyncOperationStatus.FAILED)
                await store.complete_log(log.id, 0, error, status="failed")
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
            for wp in work_packages:
                wp_id = wp.get("id") if isinstance(wp, dict) else None
                projection_written = False
                try:
                    wp_data = data_mapper.op_to_work_package_data(wp)
                    wp_id = wp_data.op_id
                    async with store.work_package_savepoint():
                        mapping = await store.get_mapping_by_op_id(wp_id)
                        fields = data_mapper.work_package_to_feishu_fields(wp_data, member_map)
                        decision = self._projection_policy.decide_work_package_projection(
                            wp_data=wp_data, mapping=mapping,
                        )
                        decompose_event = self._decompose_event(wp, wp_data, parent_ids, trace_id)
                        if decompose_event is not None:
                            await store.stage_event(decompose_event)

                        if decision.should_update_record:
                            updated = await self._bitable.update_record(decision.feishu_record_id, fields)
                            if not updated:
                                raise RuntimeError("bitable_update_rejected")
                            projection_written = True
                        else:
                            record_id = await self._bitable.create_record(fields)
                            projection_written = True
                            if not record_id:
                                raise RuntimeError("missing_bitable_record_id")
                            await store.upsert_mapping(
                                op_id=decision.op_work_package_id,
                                record_id=record_id,
                                project_id=decision.op_project_id,
                                title=decision.title,
                            )
                except Exception as exc:
                    failed += 1
                    safe_wp_id = wp_id if type(wp_id) is int and 0 < wp_id < 2**63 else None
                    reason = (
                        "openproject_projection_reconciliation_required"
                        if projection_written
                        else "openproject_projection_failed"
                    )
                    logger.error(reason, wp_id=safe_wp_id, error_type=type(exc).__name__)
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
                status = (
                    SyncOperationStatus.PARTIAL_FAILURE if processed else SyncOperationStatus.FAILED
                )
                if failed > len(errors):
                    errors.append(f"{failed - len(errors)} additional work packages failed")
                error = f"{failed} work packages failed: " + "; ".join(errors)
                result["status"] = status.value
                if status is SyncOperationStatus.FAILED:
                    result["error"] = error
            op.transition_to(status, processed_delta=processed)
            await store.complete_log(
                log.id,
                op.processed_count,
                error,
                status="completed" if status is SyncOperationStatus.SUCCEEDED else status.value,
            )

        for event in staged_events:
            await self._publish_staged_sync_event(event)
        return result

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
