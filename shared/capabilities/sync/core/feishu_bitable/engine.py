"""Feishu Bitable synchronization boundary."""

from typing import Any

from shared.core import BitableTablePort, EventPublisher, OpenProjectWorkPackagePort
from shared.schemas.event import Event, EventTypes
from shared.utils.logger import get_logger

from ..domain.sync_operation import SyncOperation, SyncOperationStatus, SyncSide
from ..domain.sync_values import ParentSubtaskRollup, SyncProjectionPolicy
from ..locking import acquire_sync_lock
from ..mapper import data_mapper
from ..outbox_delivery_use_cases import publish_staged_sync_events
from ..sync_ports import FeishuBitableSyncStore, SyncLockStore

logger = get_logger("sync_capability.feishu_bitable")


class FeishuBitableSyncEngine:
    """Synchronize Feishu Bitable subtask state back to OpenProject progress."""

    def __init__(
        self,
        sync_store: FeishuBitableSyncStore,
        lock_store: SyncLockStore,
        op_client: OpenProjectWorkPackagePort,
        bitable: BitableTablePort,
        event_publisher: EventPublisher | None = None,
        projection_policy: SyncProjectionPolicy | None = None,
    ):
        self._sync_store = sync_store
        self._lock_store = lock_store
        self._op = op_client
        self._bitable = bitable
        self._event_publisher = event_publisher
        self._projection_policy = projection_policy or SyncProjectionPolicy()

    async def sync_progress_to_openproject(
        self,
        *,
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        """Read Feishu Bitable subtasks and update OpenProject parent progress."""
        async with acquire_sync_lock(self._lock_store, "sync_feishu_to_op") as acquired:
            if not acquired:
                return {"status": "skipped", "reason": "lock_held"}
            return await self._do_sync_progress_to_openproject(trace_id=trace_id)

    async def _do_sync_progress_to_openproject(
        self,
        *,
        trace_id: str | None,
    ) -> dict[str, Any]:
        staged_events: list[Event] = []
        async with self._sync_store.transaction() as store:
            log = await store.create_log("feishu_to_op", "started")
            op = SyncOperation(operation_id=str(log.id), side=SyncSide.FEISHU_BITABLE)
            op.transition_to(SyncOperationStatus.RUNNING)
            processed = 0
            errors: list[str] = []

            failure = "feishu_bitable_read_failed"
            try:
                all_records = await self._bitable.list_all_records()
                logger.info("sync_feishu_records_found", count=len(all_records))
                failure = "feishu_bitable_sync_failed"

                subtasks = []
                for record in all_records:
                    try:
                        record_data = data_mapper.feishu_to_record_data(record)
                        subtask = self._projection_policy.subtask_rollup_item(
                            record_data
                        )
                    except Exception as exc:
                        logger.error("feishu_bitable_record_invalid", error_type=type(exc).__name__)
                        errors.append("feishu_bitable_record_invalid")
                        continue
                    if subtask is None:
                        continue
                    subtasks.append(subtask)
                    await store.upsert_subtask(
                        parent_op_id=subtask.parent_op_id,
                        record_id=subtask.feishu_record_id,
                        name=subtask.subtask_name,
                        status=subtask.subtask_status,
                    )

                for rollup in self._projection_policy.parent_rollups(subtasks):
                    try:
                        await self._update_parent_progress(rollup)
                        progress_event = self._progress_updated_event(
                            rollup,
                            trace_id=trace_id,
                        )
                        await store.stage_event(progress_event)
                        staged_events.append(progress_event)
                        processed += 1
                    except Exception as exc:
                        logger.error(
                            "feishu_bitable_progress_failed",
                            wp_id=rollup.parent_op_id,
                            error_type=type(exc).__name__,
                        )
                        errors.append(f"feishu_bitable_progress_failed: wp_id={rollup.parent_op_id}")

                await store.complete_log(log.id, processed)
                op.transition_to(
                    SyncOperationStatus.SUCCEEDED, processed_delta=processed
                )
                result = {"status": "success", "processed": processed, "errors": errors}

            except Exception as exc:
                logger.error(failure, error_type=type(exc).__name__)
                await store.complete_log(log.id, processed, failure)
                op.transition_to(SyncOperationStatus.FAILED)
                return {"status": "failed", "processed": processed, "error": failure}

        await publish_staged_sync_events(staged_events, self._sync_store, self._event_publisher)
        return result

    async def _update_parent_progress(
        self,
        rollup: ParentSubtaskRollup,
    ) -> None:
        progress = rollup.progress_percent
        await self._op.update_work_package(
            rollup.parent_op_id,
            {"percentageDone": progress},
        )
        logger.info(
            "sync_progress_updated",
            wp_id=rollup.parent_op_id,
            progress=progress,
        )

    def _progress_updated_event(
        self,
        rollup: ParentSubtaskRollup,
        *,
        trace_id: str | None,
    ) -> Event:
        return Event.create(
            event_type=EventTypes.SYNC_PROGRESS_UPDATED,
            source_agent="sync-module",
            payload={
                "parent_op_id": int(rollup.parent_op_id),
                "progress_percent": rollup.progress_percent,
                "subtask_count": len(rollup.subtasks),
                "completed_subtask_count": rollup.completed_subtask_count,
                "scope": "feishu_bitable",
            },
            trace_id=trace_id,
        )
