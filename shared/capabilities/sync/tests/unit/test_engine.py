"""
Unit Tests - SyncEngine

Core SyncEngine tests using mocked OpenProject and Bitable clients.
"""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.capabilities.sync.core import (
    FeishuBitableSyncEngine,
    OpenProjectSyncEngine,
)
from shared.capabilities.sync.core.api_use_cases import SyncApiUseCase
from shared.capabilities.sync.core.engine import SyncEngine
from shared.capabilities.sync.core.mapper import DataMapper
from shared.capabilities.sync.service.agent import SyncModule
from shared.schemas.event import EventTypes


class FakeSyncLockStore:
    def __init__(self, acquired: bool = True):
        self.acquired = acquired
        self.released: list[str] = []

    async def acquire(self, lock_name: str, locked_by: str) -> bool:
        return self.acquired

    async def release(self, lock_name: str) -> None:
        self.released.append(lock_name)


class FakeFeishuBitableSyncOperation:
    def __init__(self):
        self.subtasks: list[dict] = []
        self.staged_events: list[object] = []
        self.completed: list[dict] = []

    async def create_log(self, sync_type: str, status: str) -> object:
        return SimpleNamespace(id=1, sync_type=sync_type, status=status)

    async def complete_log(
        self,
        log_id: int,
        records_processed: int,
        error: str | None = None,
    ) -> None:
        self.completed.append(
            {
                "log_id": log_id,
                "records_processed": records_processed,
                "error": error,
            }
        )

    async def upsert_subtask(
        self,
        *,
        parent_op_id: int,
        record_id: str,
        name: str | None = None,
        status: str | None = None,
    ) -> None:
        self.subtasks.append(
            {
                "parent_op_id": parent_op_id,
                "record_id": record_id,
                "name": name,
                "status": status,
            }
        )

    async def stage_event(self, event: object) -> None:
        self.staged_events.append(event)


class FakeFeishuBitableSyncStore:
    def __init__(self):
        self.operation = FakeFeishuBitableSyncOperation()
        self.published_event_ids: list[str] = []
        self.failed_events: list[tuple[str, str]] = []

    @asynccontextmanager
    async def transaction(self):
        yield self.operation

    async def mark_event_published(self, event_id: str) -> None:
        self.published_event_ids.append(event_id)

    async def mark_event_failed(self, event_id: str, error: str) -> None:
        self.failed_events.append((event_id, error))


class FakeOpenProjectSyncOperation:
    def __init__(self):
        self.mappings_by_op_id: dict[int, SimpleNamespace] = {}
        self.staged_events: list[object] = []
        self.completed: list[dict] = []

    async def create_log(self, sync_type: str, status: str) -> object:
        return SimpleNamespace(id=1, sync_type=sync_type, status=status)

    async def complete_log(
        self,
        log_id: int,
        records_processed: int,
        error: str | None = None,
        *,
        status: str,
    ) -> None:
        self.completed.append(
            {
                "log_id": log_id,
                "status": status,
                "records_processed": records_processed,
                "error": error,
            }
        )

    async def get_mapping_by_op_id(self, op_id: int) -> object | None:
        return self.mappings_by_op_id.get(op_id)

    async def complete_create(self, reservation_id: int, record_id: str, title: str) -> None:
        mapping = self.mappings_by_op_id[reservation_id]
        mapping.feishu_record_id = record_id
        mapping.title = title

    async def stage_event(self, event: object) -> None:
        self.staged_events.append(event)


class FakeOpenProjectSyncStore:
    def __init__(self):
        self.operation = FakeOpenProjectSyncOperation()
        self.published_event_ids: list[str] = []
        self.failed_events: list[tuple[str, str]] = []

    @asynccontextmanager
    async def transaction(self):
        yield self.operation

    async def reserve_create(self, op_id: int, project_id: int | None, target: str) -> int | None:
        assert op_id not in self.operation.mappings_by_op_id
        self.operation.mappings_by_op_id[op_id] = SimpleNamespace(
            id=op_id, op_work_package_id=op_id, op_project_id=project_id,
            feishu_record_id=None, bitable_target=target,
        )
        return op_id

    async def mark_event_published(self, event_id: str) -> None:
        self.published_event_ids.append(event_id)

    async def mark_event_failed(self, event_id: str, error: str) -> None:
        self.failed_events.append((event_id, error))


@pytest.fixture
def mock_db_manager(db_session):
    """Mock DatabaseManager and yield the real db_session fixture."""
    from contextlib import asynccontextmanager

    manager = MagicMock()

    @asynccontextmanager
    async def _session():
        yield db_session

    manager.session = _session
    return manager


@pytest.fixture
def fake_lock_store():
    return FakeSyncLockStore()


@pytest.fixture
def fake_feishu_bitable_store():
    return FakeFeishuBitableSyncStore()


@pytest.fixture
def fake_openproject_store():
    return FakeOpenProjectSyncStore()


@pytest.fixture
def engine(fake_openproject_store, fake_lock_store, fake_feishu_bitable_store, mock_op_client, mock_bitable):
    return SyncEngine(
        openproject_store=fake_openproject_store,
        lock_store=fake_lock_store,
        feishu_bitable_store=fake_feishu_bitable_store,
        op_client=mock_op_client,
        bitable=mock_bitable,
    )


@pytest.fixture
def openproject_engine(fake_openproject_store, fake_lock_store, mock_op_client, mock_bitable):
    return OpenProjectSyncEngine(
        sync_store=fake_openproject_store,
        lock_store=fake_lock_store,
        op_client=mock_op_client,
        bitable=mock_bitable,
    )


@pytest.fixture
def feishu_bitable_engine(fake_lock_store, fake_feishu_bitable_store, mock_op_client, mock_bitable):
    return FeishuBitableSyncEngine(
        sync_store=fake_feishu_bitable_store,
        lock_store=fake_lock_store,
        op_client=mock_op_client,
        bitable=mock_bitable,
    )


@pytest.mark.asyncio
async def test_openproject_sync_empty(openproject_engine, mock_op_client):
    """Return success with processed=0 when OpenProject has no work packages."""
    mock_op_client.get_all_work_packages.return_value = []
    result = await openproject_engine.sync_to_bitable()
    assert result["status"] == "success"
    assert result["processed"] == 0


@pytest.mark.asyncio
async def test_openproject_sync_creates_mapping(
    openproject_engine,
    mock_op_client,
    mock_bitable,
):
    """Create a Feishu record and mapping for a new OpenProject work package."""
    mock_op_client.get_all_work_packages.return_value = [
        {
            "id": 100,
            "subject": "测试任务",
            "_links": {
                "project": {"href": "/api/v3/projects/1"},
                "status": {"title": "New"},
                "type": {"title": "Task"},
                "assignee": {"title": "张三"},
            },
            "percentageDone": 0,
            "description": {"raw": "描述"},
        }
    ]
    mock_bitable.create_record.return_value = "rec_001"

    with patch("shared.capabilities.sync.core.openproject.engine.data_mapper") as mock_mapper:
        wp_data = MagicMock()
        wp_data.op_id = 100
        wp_data.project_id = 1
        wp_data.title = "测试任务"
        wp_data.parent_id = None
        mock_mapper.op_to_work_package_data.return_value = wp_data
        mock_mapper.work_package_to_feishu_fields.return_value = {"任务名": "测试任务"}

        result = await openproject_engine.sync_to_bitable()

    assert result["status"] == "success"
    assert result["processed"] == 1
    mock_bitable.create_record.assert_called_once()


@pytest.mark.asyncio
async def test_openproject_sync_updates_existing_mapping(
    openproject_engine,
    fake_openproject_store,
    mock_op_client,
    mock_bitable,
):
    """Existing OP-to-Feishu mappings use the domain projection decision."""
    fake_openproject_store.operation.mappings_by_op_id[100] = SimpleNamespace(
        op_work_package_id=100,
        feishu_record_id="rec_existing",
        bitable_target=None,
        op_project_id=1,
        title="Old title",
    )
    mock_op_client.get_all_work_packages.return_value = [
        {
            "id": 100,
            "subject": "Updated task",
            "_links": {"type": {"title": "Task"}},
            "percentageDone": 25,
        }
    ]

    with patch("shared.capabilities.sync.core.openproject.engine.data_mapper") as mock_mapper:
        wp_data = MagicMock()
        wp_data.op_id = 100
        wp_data.project_id = 1
        wp_data.title = "Updated task"
        wp_data.parent_id = None
        mock_mapper.op_to_work_package_data.return_value = wp_data
        mock_mapper.work_package_to_feishu_fields.return_value = {
            "task": "Updated task"
        }

        result = await openproject_engine.sync_to_bitable()

    assert result["status"] == "success"
    assert result["processed"] == 1
    mock_bitable.update_record.assert_awaited_once_with(
        "rec_existing",
        {"task": "Updated task"},
    )
    mock_bitable.create_record.assert_not_called()


@pytest.mark.asyncio
async def test_openproject_sync_preserves_trace_id_on_decompose_event(
    fake_openproject_store,
    fake_lock_store,
    mock_op_client,
    mock_bitable,
):
    """OpenProject-to-PJM handoff events inherit the sync trigger trace ID."""
    event_publisher = AsyncMock()
    engine = OpenProjectSyncEngine(
        sync_store=fake_openproject_store,
        lock_store=fake_lock_store,
        op_client=mock_op_client,
        bitable=mock_bitable,
        event_publisher=event_publisher,
        decompose_filter=lambda project_id: project_id == 1,
    )
    mock_op_client.get_all_work_packages.return_value = [
        {
            "id": 101,
            "subject": "Feature X",
            "_links": {
                "project": {"title": "Project"},
                "status": {"title": "New"},
                "type": {"title": "Feature"},
                "assignee": {"href": "/api/v3/users/7"},
            },
            "percentageDone": 0,
            "description": {"raw": "Description"},
        }
    ]
    mock_bitable.create_record.return_value = "rec_101"

    with patch("shared.capabilities.sync.core.openproject.engine.data_mapper") as mock_mapper:
        wp_data = MagicMock()
        wp_data.op_id = 101
        wp_data.project_id = 1
        wp_data.title = "Feature X"
        wp_data.description = "Description"
        wp_data.parent_id = None
        wp_data.assignee = "Owner"
        mock_mapper.op_to_work_package_data.return_value = wp_data
        mock_mapper.work_package_to_feishu_fields.return_value = {"task": "Feature X"}

        result = await engine.sync_to_bitable(trace_id="trace-sync-op")

    assert result["status"] == "success"
    published_event = event_publisher.publish.await_args.args[0]
    assert published_event.event_type == "sync.task-needs-decompose"
    assert published_event.metadata.trace_id == "trace-sync-op"


@pytest.mark.asyncio
async def test_openproject_sync_stages_decompose_event_before_publish(
    fake_openproject_store,
    fake_lock_store,
    mock_op_client,
    mock_bitable,
):
    """OpenProject-to-PJM handoff events are staged in the Sync outbox."""
    event_publisher = AsyncMock()
    engine = OpenProjectSyncEngine(
        sync_store=fake_openproject_store,
        lock_store=fake_lock_store,
        op_client=mock_op_client,
        bitable=mock_bitable,
        event_publisher=event_publisher,
        decompose_filter=lambda project_id: project_id == 1,
    )
    engine._mark_sync_event_published = AsyncMock()
    engine._mark_sync_event_failed = AsyncMock()
    mock_op_client.get_all_work_packages.return_value = [
        {
            "id": 101,
            "subject": "Feature X",
            "_links": {
                "project": {"title": "Project"},
                "status": {"title": "New"},
                "type": {"title": "Feature"},
                "assignee": {"href": "/api/v3/users/7"},
            },
            "percentageDone": 0,
            "description": {"raw": "Description"},
        }
    ]
    mock_bitable.create_record.return_value = "rec_101"

    with patch("shared.capabilities.sync.core.openproject.engine.data_mapper") as mock_mapper:
        wp_data = MagicMock()
        wp_data.op_id = 101
        wp_data.project_id = 1
        wp_data.title = "Feature X"
        wp_data.description = "Description"
        wp_data.parent_id = None
        wp_data.assignee = "Owner"
        mock_mapper.op_to_work_package_data.return_value = wp_data
        mock_mapper.work_package_to_feishu_fields.return_value = {"task": "Feature X"}

        result = await engine.sync_to_bitable(trace_id="trace-sync-op")

    assert result["status"] == "success"
    assert len(fake_openproject_store.operation.staged_events) == 1
    staged_event = fake_openproject_store.operation.staged_events[0]
    assert staged_event.event_type == EventTypes.SYNC_TASK_NEEDS_DECOMPOSE
    assert staged_event.metadata.trace_id == "trace-sync-op"
    event_publisher.publish.assert_awaited_once_with(staged_event)
    engine._mark_sync_event_published.assert_awaited_once_with(staged_event)
    engine._mark_sync_event_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_openproject_member_map_config_is_injected(
    fake_openproject_store,
    fake_lock_store,
    mock_op_client,
    mock_bitable,
):
    """OpenProject sync core should not read global settings for member tables."""
    engine = OpenProjectSyncEngine(
        sync_store=fake_openproject_store,
        lock_store=fake_lock_store,
        op_client=mock_op_client,
        bitable=mock_bitable,
        member_table_app_token="app_token",
        member_table_id="member_table",
    )
    mock_bitable.list_all_records.return_value = [{"fields": {"name": "Alice"}}]

    with patch("shared.capabilities.sync.core.openproject.engine.data_mapper") as mock_mapper:
        mock_mapper.build_member_map.return_value = {"Alice": "ou_alice"}

        result = await engine._load_member_map()

    mock_bitable.list_all_records.assert_awaited_once_with(
        app_token="app_token",
        table_id="member_table",
    )
    assert result == {"Alice": "ou_alice"}


@pytest.mark.asyncio
async def test_openproject_member_map_skips_without_config(
    openproject_engine,
    mock_bitable,
):
    result = await openproject_engine._load_member_map()

    assert result == {}
    mock_bitable.list_all_records.assert_not_awaited()


@pytest.mark.asyncio
async def test_feishu_bitable_sync_empty(feishu_bitable_engine, mock_bitable):
    """Return success with processed=0 when Feishu Bitable has no records."""
    mock_bitable.list_all_records.return_value = []
    result = await feishu_bitable_engine.sync_progress_to_openproject()
    assert result["status"] == "success"
    assert result["processed"] == 0


@pytest.mark.asyncio
async def test_feishu_bitable_sync_rolls_up_parent_progress(
    feishu_bitable_engine,
    fake_feishu_bitable_store,
    mock_op_client,
    mock_bitable,
):
    """Parent progress is derived through the Sync projection policy."""
    mock_bitable.list_all_records.return_value = [
        {
            "record_id": "rec_done",
            "fields": {
                DataMapper.FIELD_PARENT_OP_ID: 123.0,
                DataMapper.FIELD_SUBTASK_NAME: "A",
                DataMapper.FIELD_SUBTASK_STATUS: "完成",
            },
        },
        {
            "record_id": "rec_open",
            "fields": {
                DataMapper.FIELD_PARENT_OP_ID: 123.0,
                DataMapper.FIELD_SUBTASK_NAME: "B",
                DataMapper.FIELD_SUBTASK_STATUS: "进行中",
            },
        },
    ]

    result = await feishu_bitable_engine.sync_progress_to_openproject()

    assert result["status"] == "success"
    assert result["processed"] == 1
    mock_op_client.update_work_package.assert_awaited_once_with(
        123,
        {"percentageDone": 50},
    )
    assert fake_feishu_bitable_store.operation.subtasks == [
        {
            "parent_op_id": 123,
            "record_id": "rec_done",
            "name": "A",
            "status": "完成",
        },
        {
            "parent_op_id": 123,
            "record_id": "rec_open",
            "name": "B",
            "status": "进行中",
        },
    ]
    [staged_event] = fake_feishu_bitable_store.operation.staged_events
    assert staged_event.event_type == EventTypes.SYNC_PROGRESS_UPDATED
    assert staged_event.payload == {
        "parent_op_id": 123,
        "progress_percent": 50,
        "subtask_count": 2,
        "completed_subtask_count": 1,
        "scope": "feishu_bitable",
    }


@pytest.mark.asyncio
async def test_feishu_bitable_sync_publishes_staged_progress_event(
    fake_lock_store,
    fake_feishu_bitable_store,
    mock_op_client,
    mock_bitable,
):
    """Feishu progress updates are staged before post-commit publishing."""
    publisher = AsyncMock()
    engine = FeishuBitableSyncEngine(
        sync_store=fake_feishu_bitable_store,
        lock_store=fake_lock_store,
        op_client=mock_op_client,
        bitable=mock_bitable,
        event_publisher=publisher,
    )
    mock_bitable.list_all_records.return_value = [
        {
            "record_id": "rec_done",
            "fields": {
                DataMapper.FIELD_PARENT_OP_ID: 123.0,
                DataMapper.FIELD_SUBTASK_STATUS: "完成",
            },
        }
    ]

    result = await engine.sync_progress_to_openproject(trace_id="trace-sync")

    assert result["status"] == "success"
    [staged_event] = fake_feishu_bitable_store.operation.staged_events
    assert staged_event.event_type == EventTypes.SYNC_PROGRESS_UPDATED
    assert staged_event.metadata.trace_id == "trace-sync"
    publisher.publish.assert_awaited_once_with(staged_event)
    assert fake_feishu_bitable_store.published_event_ids == [staged_event.event_id]
    assert fake_feishu_bitable_store.failed_events == []


@pytest.mark.asyncio
async def test_full_sync(engine, mock_op_client, mock_bitable):
    """Full sync should call both split sync boundaries."""
    mock_op_client.get_all_work_packages.return_value = []
    mock_bitable.list_all_records.return_value = []

    result = await engine.full_sync()
    assert result["status"] == "success"
    assert result["total_processed"] == 0
    assert "op_to_feishu" in result
    assert "feishu_to_op" in result


@pytest.mark.asyncio
async def test_full_sync_exposes_openproject_read_failure(engine, mock_op_client):
    mock_op_client.get_all_work_packages.side_effect = RuntimeError("private-provider-body")

    result = await engine.full_sync()

    assert result["status"] == "partial_failure"
    assert result["total_processed"] == 0
    assert result["errors"] == ["openproject_read_failed"]
    assert result["op_to_feishu"]["status"] == "failed"
    assert result["feishu_to_op"]["status"] == "success"


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 25])
async def test_openproject_sync_bounds_malformed_row_errors(
    openproject_engine, mock_op_client, mock_bitable, fake_openproject_store, count,
):
    mock_op_client.get_all_work_packages.return_value = [
        {"id": 300 + index, "_links": None, "subject": "private-provider-data"}
        for index in range(count)
    ]

    result = await openproject_engine.sync_to_bitable()

    assert result["status"] == "failed"
    assert result["processed"] == 0
    assert result["errors"][0] == "openproject_projection_failed: wp_id=300"
    assert len(result["errors"]) == (1 if count == 1 else 11)
    assert result["error"].startswith(f"{count} work packages failed: ")
    assert "private-provider-data" not in result["error"]
    [log] = fake_openproject_store.operation.completed
    assert log["status"] == "failed"
    assert log["error"] == result["error"]
    mock_bitable.create_record.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "fault", "status", "event_type"),
    [
        ("feishu_bitable", "read", "failed", EventTypes.SYNC_FAILED),
        ("full", "read", "partial_failure", EventTypes.SYNC_COMPLETED),
        ("full", "both_reads", "failed", EventTypes.SYNC_FAILED),
        ("full", "row", "success", EventTypes.SYNC_COMPLETED),
    ],
)
async def test_reverse_sync_diagnostics_are_safe_in_api_log_and_outbox(
    engine, mock_bitable, mock_op_client, fake_feishu_bitable_store,
    scope, fault, status, event_type,
):
    sentinel = "synthetic-provider-private-error"
    if fault in {"read", "both_reads"}:
        mock_bitable.list_all_records.side_effect = RuntimeError(sentinel)
        expected = ["feishu_bitable_read_failed"]
        if fault == "both_reads":
            mock_op_client.get_all_work_packages.side_effect = RuntimeError(sentinel)
            expected.insert(0, "openproject_read_failed")
    else:
        mock_bitable.list_all_records.return_value = [
            {"record_id": sentinel, "fields": {DataMapper.FIELD_PARENT_OP_ID: sentinel}},
            {"record_id": "rec_11", "fields": {DataMapper.FIELD_PARENT_OP_ID: 11}},
        ]
        mock_op_client.update_work_package.side_effect = RuntimeError(sentinel)
        expected = ["feishu_bitable_record_invalid", "feishu_bitable_progress_failed: wp_id=11"]

    outbox = AsyncMock()
    publisher = AsyncMock()
    publisher.publish.return_value = True
    agent = SyncModule(event_publisher=publisher, outbox_store=outbox)
    agent._sync_engine = engine
    sync_api = SyncApiUseCase(agent)
    trigger = (
        sync_api.trigger_sync if scope == "full" else sync_api.trigger_feishu_bitable_sync
    )
    response = await trigger()

    events = [call.args[0] for call in outbox.add.await_args_list]
    assert [event.event_type for event in events] == [EventTypes.SYNC_STARTED, event_type]
    assert events[1].payload["scope"] == scope
    assert response["status"] == status
    assert response["total_processed"] == 0
    [log] = fake_feishu_bitable_store.operation.completed
    if event_type == EventTypes.SYNC_FAILED:
        assert response["error"] == events[1].payload["error"] == "; ".join(expected)
        assert response["errors"] == (expected if scope == "full" else [])
    else:
        assert response["errors"] == events[1].payload["errors"] == expected
        assert events[1].payload["synced_count"] == 0
    assert log["error"] == (None if fault == "row" else "feishu_bitable_read_failed")
    assert sentinel not in str(response)
    assert sentinel not in str(events[1].payload)
