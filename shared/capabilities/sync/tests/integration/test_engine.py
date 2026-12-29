"""
Integration Tests - SyncEngine (requires PostgreSQL)

Tests that exercise SyncEngine with real database operations.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY
from sqlalchemy import select

from shared.capabilities.sync.api.sync import get_sync_api_use_case, router
from shared.capabilities.sync.core.api_use_cases import SyncApiUseCase
from shared.capabilities.sync.core.engine import SyncEngine
from shared.capabilities.sync.db.database import DatabaseManager
from shared.capabilities.sync.db.repository import SyncMappingRepository
from shared.capabilities.sync.db.sync_stores import (
    SqlAlchemyFeishuBitableSyncStore,
    SqlAlchemyOpenProjectSyncStore,
    SqlAlchemySyncLockStore,
)
from shared.capabilities.sync.models.sync import SyncEventOutbox, SyncLog, SyncMapping
from shared.capabilities.sync.service.agent import SyncModule
from shared.schemas.event import EventTypes


@pytest.fixture
def mock_db_manager(db_session):
    """DatabaseManager wrapping real db_session"""
    from contextlib import asynccontextmanager

    manager = MagicMock()

    @asynccontextmanager
    async def _session():
        yield db_session

    manager.session = _session
    return manager


@pytest.fixture
def engine(mock_db_manager, mock_op_client, mock_bitable):
    return SyncEngine(
        openproject_store=SqlAlchemyOpenProjectSyncStore(mock_db_manager),
        lock_store=SqlAlchemySyncLockStore(mock_db_manager),
        feishu_bitable_store=SqlAlchemyFeishuBitableSyncStore(mock_db_manager),
        op_client=mock_op_client,
        bitable=mock_bitable,
    )


@pytest.mark.asyncio
async def test_sync_op_to_feishu_updates_existing(engine, mock_op_client, mock_bitable, db_session):
    """Update an existing Feishu record instead of creating a new one."""
    # Create an existing mapping first.
    repo = SyncMappingRepository(db_session)
    await repo.upsert(op_id=200, record_id="rec_existing", project_id=1, title="旧任务")

    mock_op_client.get_all_work_packages.return_value = [
        {
            "id": 200,
            "subject": "更新任务",
            "_links": {
                "project": {"href": "/api/v3/projects/1"},
                "status": {"title": "In Progress"},
                "type": {"title": "Task"},
                "assignee": {"title": "李四"},
            },
            "percentageDone": 50,
            "description": {"raw": ""},
        }
    ]

    with patch("shared.capabilities.sync.core.openproject.engine.data_mapper") as mock_mapper:
        wp_data = MagicMock()
        wp_data.op_id = 200
        wp_data.project_id = 1
        wp_data.title = "更新任务"
        wp_data.parent_id = None
        mock_mapper.op_to_work_package_data.return_value = wp_data
        mock_mapper.work_package_to_feishu_fields.return_value = {"任务名": "更新任务"}

        result = await engine.sync_op_to_feishu()

    assert result["status"] == "success"
    assert result["processed"] == 1
    mock_bitable.update_record.assert_called_once()
    mock_bitable.create_record.assert_not_called()


@pytest.mark.asyncio
async def test_sync_op_to_feishu_lock_held(engine, db_session):
    """Skip sync when the lock is held."""
    from shared.capabilities.sync.db.repository import SyncLockRepository

    lock_repo = SyncLockRepository(db_session)
    await lock_repo.acquire("sync_op_to_feishu", "other-agent")

    result = await engine.sync_op_to_feishu()
    assert result["status"] == "skipped"
    assert result["reason"] == "lock_held"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "http_status", "status", "log_status", "mapped_ids", "terminal_event"),
    [
        ("row", 502, "failed", "failed", [], EventTypes.SYNC_FAILED),
        ("partial", 200, "partial_failure", "partial_failure", [1, 3], EventTypes.SYNC_COMPLETED),
        ("group", 502, "failed", "failed", [], EventTypes.SYNC_FAILED),
        ("mixed", 200, "partial_failure", "partial_failure", [1, 3], EventTypes.SYNC_COMPLETED),
        ("empty", 200, "success", "completed", [], EventTypes.SYNC_COMPLETED),
    ],
)
async def test_openproject_sync_reports_committed_outcome(
    db_session, mock_op_client, mock_bitable, case, http_status, status, log_status,
    mapped_ids, terminal_event,
):
    publisher = AsyncMock()
    publisher.publish.return_value = True
    db = DatabaseManager(database_url=db_session.bind.url.render_as_string(hide_password=False))
    agent = SyncModule(db=db, event_publisher=publisher)
    agent._sync_engine = SyncEngine(
        openproject_store=SqlAlchemyOpenProjectSyncStore(db),
        lock_store=SqlAlchemySyncLockStore(db),
        feishu_bitable_store=SqlAlchemyFeishuBitableSyncStore(db),
        op_client=mock_op_client,
        bitable=mock_bitable,
        event_publisher=publisher,
        decompose_filter=lambda project_id: project_id == 1,
    )
    work_packages = [
        {
            "id": wp_id,
            "subject": "Synthetic work package",
            "_links": {
                "type": {"title": "Feature"},
                "project": {"href": "/api/v3/projects/1"},
            },
        }
        for wp_id in (1, 2, 3)
    ]
    if case == "row":
        mock_op_client.get_all_work_packages.return_value = [work_packages[1]]
        mock_bitable.create_record.side_effect = RuntimeError("private-provider-body")
    elif case == "partial":
        mock_op_client.get_all_work_packages.return_value = work_packages
        mock_bitable.create_record.side_effect = ["rec_1", "r" * 65, "rec_3"]
    elif case in {"group", "mixed"}:
        work_packages[0]["_links"]["assignee"] = {"href": "/api/v3/users/42"}
        work_packages[1]["_links"]["assignee"] = {"href": "/api/v3/groups/42"}
        work_packages[2]["_links"]["assignee"] = {"href": None}
        mock_op_client.get_all_work_packages.return_value = (
            work_packages if case == "mixed" else [work_packages[1]]
        )
        mock_bitable.create_record.side_effect = ["rec_1", "rec_2", "rec_3"]

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_sync_api_use_case] = lambda: SyncApiUseCase(agent)
    def runs_by_status():
        return {
            label: REGISTRY.get_sample_value(
                "wisdoverse-cell_sync_runs_total", {"triggered_by": "api", "status": label}
            ) or 0
            for label in ("success", "partial_failure", "failed")
        }

    def records_processed():
        return REGISTRY.get_sample_value(
            "wisdoverse-cell_sync_records_processed_total", {"direction": "openproject"}
        ) or 0

    before_runs = runs_by_status()
    before_processed = records_processed()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/v1/sync/openproject/trigger")
        async with db.session() as session:
            log = await session.scalar(select(SyncLog).where(SyncLog.sync_type == "op_to_feishu"))
            mappings = list(await session.scalars(
                select(SyncMapping.op_work_package_id)
                .where(SyncMapping.feishu_record_id.is_not(None))
                .order_by(SyncMapping.op_work_package_id)
            ))
            events = list(await session.scalars(select(SyncEventOutbox)))
    finally:
        await db.close()

    assert response.status_code == http_status
    assert response.json()["status"] == status
    assert response.json()["total_processed"] == len(mapped_ids)
    assert log.status == log_status
    assert log.records_processed == len(mapped_ids)
    assert mappings == mapped_ids
    assert all(event.status == "published" for event in events)
    assert sorted(
        event.payload["wp_id"] for event in events
        if event.event_type == EventTypes.SYNC_TASK_NEEDS_DECOMPOSE
    ) == mapped_ids
    assert [event.event_type for event in events if event.event_type in {
        EventTypes.SYNC_COMPLETED, EventTypes.SYNC_FAILED,
    }] == [terminal_event]
    terminal = next(event for event in events if event.event_type == terminal_event)
    assert terminal.payload["scope"] == "openproject"
    assert terminal.trace_id == next(
        event.trace_id for event in events if event.event_type == EventTypes.SYNC_STARTED
    )
    if terminal_event == EventTypes.SYNC_COMPLETED:
        assert terminal.payload["synced_count"] == len(mapped_ids)
        assert terminal.payload["errors"] == response.json()["errors"]
    if case == "row":
        assert response.json()["error"] == log.error_message == terminal.payload["error"]
        assert response.json()["errors"] == ["openproject_projection_reconciliation_required: wp_id=2"]
    elif case == "partial":
        diagnostic = "openproject_projection_reconciliation_required: wp_id=2"
        assert response.json()["errors"] == [diagnostic]
        assert diagnostic in log.error_message
    elif case in {"group", "mixed"}:
        assert response.json()["errors"] == ["openproject_projection_failed: wp_id=2"]
        assert mock_bitable.create_record.await_count == len(mapped_ids)
        assert sorted(
            (event.payload["wp_id"], event.payload["assignee_id"]) for event in events
            if event.event_type == EventTypes.SYNC_TASK_NEEDS_DECOMPOSE
        ) == ([(1, 42), (3, None)] if case == "mixed" else [])
    assert "private-provider-body" not in response.text
    assert "private-provider-body" not in str(log.error_message)
    assert "private-provider-body" not in str(terminal.payload)
    assert {
        label: value - before_runs[label] for label, value in runs_by_status().items()
    } == {label: int(label == status) for label in before_runs}
    assert records_processed() - before_processed == len(mapped_ids)
