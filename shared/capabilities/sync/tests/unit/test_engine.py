"""
Unit Tests - SyncEngine

Core SyncEngine tests using mocked OpenProject and Bitable clients.
"""

from asyncio import CancelledError
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.processors import format_exc_info
from structlog.testing import capture_logs

from shared.capabilities.sync.core import (
    FeishuBitableSyncEngine,
    OpenProjectSyncEngine,
)
from shared.capabilities.sync.core.api_use_cases import SyncApiUseCase
from shared.capabilities.sync.core.engine import SyncEngine
from shared.capabilities.sync.core.mapper import DataMapper
from shared.capabilities.sync.service.agent import SyncModule
from shared.schemas.event import Event, EventTypes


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
        self.staged_events: list[Event] = []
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

    async def stage_event(self, event: Event) -> None:
        self.staged_events.append(event)


class FakeOpenProjectSyncOperation:
    def __init__(self):
        self.mappings_by_op_id: dict[int, SimpleNamespace] = {}
        self.staged_events: list[Event] = []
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

    async def stage_event(self, event: Event) -> None:
        self.staged_events.append(event)


class FakeSyncStore:
    def __init__(self, operation):
        self.operation = operation
        self.committed_events: list[Event] = []
        self.published_attempts: list[str] = []
        self.failed_attempts: list[tuple[str, str]] = []
        self.mark_published_error: BaseException | None = None
        self.mark_failed_error: BaseException | None = None

    @asynccontextmanager
    async def transaction(self):
        before = len(self.operation.staged_events)
        yield self.operation
        self.committed_events.extend(self.operation.staged_events[before:])

    async def mark_event_published(self, event_id: str) -> None:
        self.published_attempts.append(event_id)
        if self.mark_published_error is not None:
            raise self.mark_published_error

    async def mark_event_failed(self, event_id: str, error: str) -> None:
        self.failed_attempts.append((event_id, error))
        if self.mark_failed_error is not None:
            raise self.mark_failed_error


class FakeOpenProjectSyncStore(FakeSyncStore):
    def __init__(self):
        super().__init__(FakeOpenProjectSyncOperation())

    async def reserve_create(self, op_id: int, project_id: int | None, target: str) -> int | None:
        assert op_id not in self.operation.mappings_by_op_id
        self.operation.mappings_by_op_id[op_id] = SimpleNamespace(
            id=op_id, op_work_package_id=op_id, op_project_id=project_id,
            feishu_record_id=None, bitable_target=target,
        )
        return op_id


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
    return FakeSyncStore(FakeFeishuBitableSyncOperation())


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
async def test_openproject_sync_requires_canonical_user_links_for_decomposition(
    fake_openproject_store, fake_lock_store, mock_op_client, mock_bitable, mock_event_bus,
):
    def work_package(wp_id, *, wp_type="Task", project_id=1, **links):
        return {
            "id": wp_id,
            "subject": "Synthetic work package",
            "_links": {
                "type": {"title": wp_type},
                "project": {"href": f"/api/v3/projects/{project_id}"},
                **links,
            },
        }

    invalid_hrefs = [
        "/api/v3/groups/42",
        "https://openproject.example/api/v3/users/42",
        "/api/v3/users/42/",
        "/api/v3/users/42?detail=true",
        "/api/v3/users/042",
        "/api/v3/users/0",
        "/api/v3/users/-1",
        "/api/v3/users/2147483648",
        "/api/v3/users/４２",
        "",
        42,
        True,
        [],
        {},
    ]
    invalid_rows = [
        work_package(wp_id, assignee={"href": href})
        for wp_id, href in enumerate(invalid_hrefs, start=101)
    ]
    invalid_link = {"href": "synthetic-malformed-link"}
    parent = {"href": "/api/v3/work_packages/201"}
    excluded_rows = [
        work_package(201, assignee=invalid_link),
        work_package(202, wp_type="Epic", parent=parent, assignee=invalid_link),
        work_package(203, wp_type="Bug", assignee=invalid_link),
        work_package(204, project_id=2, assignee=invalid_link),
        work_package(205, project={}, assignee={"href": "/api/v3/users/42"}),
    ]
    valid_rows = [
        work_package(301, parent=parent, assignee={"href": "/api/v3/users/42"}),
        work_package(302, wp_type="Feature", assignee={"href": "/api/v3/users/2147483647"}),
        work_package(303),
        work_package(304, assignee={"title": "Unassigned"}),
        work_package(305, assignee={"href": None}),
    ]
    mock_op_client.get_all_work_packages.return_value = invalid_rows + excluded_rows + valid_rows
    engine = OpenProjectSyncEngine(
        sync_store=fake_openproject_store,
        lock_store=fake_lock_store,
        op_client=mock_op_client,
        bitable=mock_bitable,
        event_publisher=mock_event_bus,
        decompose_filter=lambda project_id: project_id != 2,
    )

    result = await engine.sync_to_bitable()

    events = fake_openproject_store.committed_events
    assert [(event.payload["wp_id"], event.payload["assignee_id"]) for event in events] == [
        (301, 42), (302, 2147483647), (303, None), (304, None), (305, None),
    ]
    assert [call.args[0] for call in mock_event_bus.publish.await_args_list] == events
    assert set(fake_openproject_store.operation.mappings_by_op_id) == {
        row["id"] for row in excluded_rows + valid_rows
    }
    assert result["processed"] == len(excluded_rows) + len(valid_rows)
    assert mock_bitable.create_record.await_count == result["processed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["openproject", "feishu_bitable"])
@pytest.mark.parametrize(
    ("case", "failure_reason"),
    [
        ("accepted", None),
        ("rejected", "sync_event_publish_rejected"),
        ("publisher_error", "sync_event_publish_failed"),
        ("mark_published_error", None),
        ("mark_failed_error", "sync_event_publish_failed"),
        ("missing_publisher", None),
        ("cancelled", None),
        ("mark_published_cancelled", None),
        ("mark_failed_cancelled", "sync_event_publish_rejected"),
    ],
)
async def test_sync_event_delivery_after_commit(
    scope, case, failure_reason, fake_lock_store, fake_openproject_store,
    fake_feishu_bitable_store, mock_op_client, mock_bitable,
):
    provider_sentinel = "synthetic-publisher-private-error"
    store_sentinel = "synthetic-store-private-error"
    publisher = AsyncMock()
    event_publisher = None if case == "missing_publisher" else publisher

    if scope == "openproject":
        store = fake_openproject_store
        mock_op_client.get_all_work_packages.return_value = [
            {
                "id": 101,
                "subject": "Feature X",
                "_links": {
                    "project": {"href": "/api/v3/projects/1", "title": "Project"},
                    "type": {"title": "Feature"},
                },
            }
        ]
        engine = OpenProjectSyncEngine(
            sync_store=store,
            lock_store=fake_lock_store,
            op_client=mock_op_client,
            bitable=mock_bitable,
            event_publisher=event_publisher,
            decompose_filter=lambda project_id: project_id == 1,
        )
        sync = engine.sync_to_bitable
        event_type = EventTypes.SYNC_TASK_NEEDS_DECOMPOSE
    else:
        store = fake_feishu_bitable_store
        mock_bitable.list_all_records.return_value = [
            {
                "record_id": "rec_done",
                "fields": {
                    DataMapper.FIELD_PARENT_OP_ID: 123.0,
                    DataMapper.FIELD_SUBTASK_STATUS: "完成",
                },
            }
        ]
        engine = FeishuBitableSyncEngine(
            sync_store=store,
            lock_store=fake_lock_store,
            op_client=mock_op_client,
            bitable=mock_bitable,
            event_publisher=event_publisher,
        )
        sync = engine.sync_progress_to_openproject
        event_type = EventTypes.SYNC_PROGRESS_UPDATED

    publish_observations = []

    async def publish(_event):
        publish_observations.append(
            (
                store.committed_events.copy(),
                store.published_attempts.copy(),
                store.failed_attempts.copy(),
            )
        )
        if case in {"publisher_error", "mark_failed_error"}:
            raise RuntimeError(provider_sentinel)
        if case == "cancelled":
            raise CancelledError()
        return case not in {"rejected", "mark_failed_cancelled"}

    publisher.publish.side_effect = publish
    if case == "mark_published_error":
        store.mark_published_error = RuntimeError(store_sentinel)
    if case == "mark_failed_error":
        store.mark_failed_error = RuntimeError(store_sentinel)
    if case == "mark_published_cancelled":
        store.mark_published_error = CancelledError()
    if case == "mark_failed_cancelled":
        store.mark_failed_error = CancelledError()

    cancellation = pytest.raises(CancelledError) if case.endswith("cancelled") else nullcontext()
    with capture_logs(processors=[format_exc_info]) as logs, cancellation:
        assert await sync(trace_id="trace-sync") == {"status": "success", "processed": 1, "errors": []}

    assert len(fake_lock_store.released) == 1
    [sync_log] = store.operation.completed
    assert sync_log["records_processed"] == 1
    assert sync_log["error"] is None
    assert store.committed_events == store.operation.staged_events
    if case == "missing_publisher":
        publisher.publish.assert_not_awaited()
        assert [event.event_type for event in store.committed_events] == (
            [] if scope == "openproject" else [event_type]
        )
        assert store.published_attempts == []
        assert store.failed_attempts == []
    else:
        [staged_event] = store.committed_events
        assert staged_event.event_type == event_type
        assert staged_event.metadata.trace_id == "trace-sync"
        publisher.publish.assert_awaited_once_with(staged_event)
        assert publish_observations == [([staged_event], [], [])]
        assert store.published_attempts == (
            [staged_event.event_id] if case == "accepted" or case.startswith("mark_published") else []
        )
        assert store.failed_attempts == (
            [(staged_event.event_id, failure_reason)] if failure_reason is not None else []
        )

    if not case.endswith("cancelled") and (failure_reason is not None or case == "mark_published_error"):
        assert any(log["log_level"] in {"warning", "error"} for log in logs)
    for sentinel in (provider_sentinel, store_sentinel):
        assert sentinel not in repr(logs)
        assert all(sentinel not in reason for _, reason in store.failed_attempts)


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
