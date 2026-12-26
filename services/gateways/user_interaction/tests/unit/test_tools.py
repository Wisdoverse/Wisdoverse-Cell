"""Unit tests for ToolExecutor handlers."""
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agents.chat_agent.core.approval_ports import PendingBitableOperationStore
from agents.chat_agent.core.config import ChatAgentCoreConfig
from shared.integrations.feishu.cards.builder import CARD_SIZE_LIMIT
from shared.integrations.feishu.cards.tools import FeishuToolCardRenderer


class FakeApprovalGate:
    def __init__(self):
        self.ensure_approved_for_sensitive_action = AsyncMock(return_value=None)


@pytest.fixture
def tool_dependencies():
    from agents.chat_agent.core.tools import (
        ToolDependencies,
        configure_tool_dependencies,
    )

    mock_op = AsyncMock()
    mock_bitable = AsyncMock()
    mock_bitable.list_fields.return_value = [{"field_name": "Assignee", "type": 11}]
    mock_messenger = AsyncMock()
    mock_contact_lookup = AsyncMock()
    mock_event_publisher = AsyncMock()
    mock_event_publisher.publish_sync_trigger = AsyncMock(return_value=True)
    mock_card_operation_store = AsyncMock()
    mock_daily_progress_store = AsyncMock()
    pending_bitable_store = AsyncMock(spec=PendingBitableOperationStore)
    pending_bitable_store.save.return_value = True
    card_renderer = FeishuToolCardRenderer()
    approval_gate = FakeApprovalGate()
    configure_tool_dependencies(
        ToolDependencies(
            op_client=mock_op,
            bitable=mock_bitable,
            messenger=mock_messenger,
            contact_lookup=mock_contact_lookup,
            card_renderer=card_renderer,
            event_publisher=mock_event_publisher,
            card_operation_store=mock_card_operation_store,
            daily_progress_store=mock_daily_progress_store,
            pending_bitable_store=pending_bitable_store,
            approval_gate=approval_gate,
            config=ChatAgentCoreConfig.from_values(
                redis_url="redis://redis:6379/2",
                feishu_bitable_app_token="app-token",
                feishu_bitable_member_table_id="member-table",
                feishu_bitable_table_id="task-table",
                feishu_bitable_category_table_id="category-table",
                feishu_bitable_report_table_id="report-table",
            ),
        )
    )
    yield {
        "op": mock_op,
        "bitable": mock_bitable,
        "messenger": mock_messenger,
        "contact_lookup": mock_contact_lookup,
        "card_renderer": card_renderer,
        "event_publisher": mock_event_publisher,
        "card_operation_store": mock_card_operation_store,
        "daily_progress_store": mock_daily_progress_store,
        "pending_bitable_store": pending_bitable_store,
        "approval_gate": approval_gate,
    }
    configure_tool_dependencies(None)


@pytest.fixture
def executor(tool_dependencies):
    from agents.chat_agent.core.tools import ToolExecutor

    return ToolExecutor


@pytest.mark.asyncio
async def test_sync_now_publishes_event(executor, tool_dependencies):
    """sync_now publishes a sync.trigger command through the gateway publisher."""
    publisher = tool_dependencies["event_publisher"]

    result_str = await executor.execute("sync_now", {})

    result = json.loads(result_str)
    assert result["success"] is True
    assert "触发" in result["message"]
    publisher.publish_sync_trigger.assert_awaited_once_with(scope="full")


@pytest.mark.asyncio
async def test_sync_openproject_publishes_scoped_event(executor, tool_dependencies):
    """sync_openproject publishes an OpenProject-scoped sync.trigger command."""
    publisher = tool_dependencies["event_publisher"]

    result_str = await executor.execute("sync_openproject", {})

    result = json.loads(result_str)
    assert result["success"] is True
    publisher.publish_sync_trigger.assert_awaited_once_with(scope="openproject")


@pytest.mark.asyncio
async def test_sync_feishu_bitable_publishes_scoped_event(executor, tool_dependencies):
    """sync_feishu_bitable publishes a Bitable-scoped sync.trigger command."""
    publisher = tool_dependencies["event_publisher"]

    result_str = await executor.execute("sync_feishu_bitable", {})

    result = json.loads(result_str)
    assert result["success"] is True
    publisher.publish_sync_trigger.assert_awaited_once_with(scope="feishu_bitable")


@pytest.mark.asyncio
async def test_sync_now_publish_failure(executor, tool_dependencies):
    """Gateway publisher failures return an error."""
    publisher = tool_dependencies["event_publisher"]
    publisher.publish_sync_trigger.return_value = False

    result_str = await executor.execute("sync_now", {})

    result = json.loads(result_str)
    assert "error" in result or result.get("success") is not True
    assert "失败" in result.get("error", result.get("message", ""))


@pytest.mark.asyncio
async def test_list_card_operations_uses_injected_store(executor, tool_dependencies):
    """list_card_operations reads card-operation rows through the injected store."""
    store = tool_dependencies["card_operation_store"]
    store.query = AsyncMock(
        return_value=[
            SimpleNamespace(
                action="confirm_create",
                user_name="Alice",
                assignee_name="Bob",
                record_id="rec_1",
                result="success",
                created_at=datetime(2026, 5, 17, tzinfo=UTC),
                error_message="",
            )
        ]
    )

    result_str = await executor.execute(
        "list_card_operations",
        {"user_id": "ou_user_1", "action": "confirm_create", "limit": 5},
    )

    result = json.loads(result_str)
    assert result["total"] == 1
    assert result["operations"][0]["record_id"] == "rec_1"
    store.query.assert_awaited_once_with(
        user_id="ou_user_1",
        action="confirm_create",
        limit=5,
    )


@pytest.mark.asyncio
async def test_update_daily_progress_uses_injected_store(executor, tool_dependencies):
    """update_daily_progress updates progress through the injected store."""
    store = tool_dependencies["daily_progress_store"]
    bitable = tool_dependencies["bitable"]
    progress = SimpleNamespace(
        id=1,
        user_id="ou_user_1",
        date=datetime(2026, 5, 17, tzinfo=UTC).date(),
        task_record_id="rec_task_1",
        task_title="Build report",
        status="completed",
    )
    store.update_progress = AsyncMock(return_value=progress)
    store.get_pending = AsyncMock(return_value=[SimpleNamespace(status="completed")])
    bitable.update_record = AsyncMock()

    result_str = await executor.execute(
        "update_daily_progress",
        {"progress_id": 1, "status": "completed", "note": "done"},
    )

    result = json.loads(result_str)
    assert result["success"] is True
    assert result["all_tasks_updated"] is True
    store.update_progress.assert_awaited_once_with(1, "completed", note="done")
    store.get_pending.assert_awaited_once_with("ou_user_1", progress.date)
    bitable.update_record.assert_awaited_once_with("rec_task_1", {"状态": "已完成"})


@pytest.mark.asyncio
async def test_update_daily_progress_keeps_pending_items_open(
    executor, tool_dependencies,
):
    """Pending remaining rows should keep all_tasks_updated false."""
    store = tool_dependencies["daily_progress_store"]
    bitable = tool_dependencies["bitable"]
    progress = SimpleNamespace(
        id=1,
        user_id="ou_user_1",
        date=datetime(2026, 5, 17, tzinfo=UTC).date(),
        task_record_id="rec_task_1",
        task_title="Build report",
        status="blocked",
    )
    store.update_progress = AsyncMock(return_value=progress)
    store.get_pending = AsyncMock(
        return_value=[
            SimpleNamespace(status="blocked"),
            SimpleNamespace(status="pending"),
        ]
    )
    bitable.update_record = AsyncMock()

    result_str = await executor.execute(
        "update_daily_progress",
        {"progress_id": 1, "status": "blocked", "note": "waiting"},
    )

    result = json.loads(result_str)
    assert result["success"] is True
    assert result["status"] == "blocked"
    assert "all_tasks_updated" not in result
    bitable.update_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_unknown_tool(executor):
    """Unknown tool names return an error response."""
    result_str = await executor.execute("nonexistent_tool", {})
    result = json.loads(result_str)
    assert "error" in result
    assert "未知工具" in result["error"]


@pytest.mark.asyncio
async def test_get_work_packages(executor, tool_dependencies):
    """get_work_packages calls the OpenProject port and returns formatted JSON."""
    mock_op = tool_dependencies["op"]
    mock_op.get_work_packages = AsyncMock(return_value=[
        {
            "id": 1,
            "subject": "测试任务",
            "_links": {
                "status": {"title": "New"},
                "assignee": {"title": "张三"},
            },
            "percentageDone": 30,
            "dueDate": "2026-04-01",
        },
        {
            "id": 2,
            "subject": "另一个任务",
            "_links": {
                "status": {"title": "In Progress"},
                "assignee": {"title": "李四"},
            },
            "percentageDone": 60,
            "dueDate": None,
        },
    ])

    result_str = await executor.execute("get_work_packages", {"project_id": 1, "limit": 10})

    result = json.loads(result_str)
    assert "work_packages" in result
    assert result["total"] == 2
    assert result["work_packages"][0]["id"] == 1
    assert result["work_packages"][0]["subject"] == "测试任务"
    assert result["work_packages"][0]["status"] == "New"
    assert result["work_packages"][0]["assignee"] == "张三"
    assert result["work_packages"][1]["progress"] == 60
    mock_op.get_work_packages.assert_called_once_with(project_id=1, page_size=10)


@pytest.mark.asyncio
async def test_update_progress_validates_range(executor):
    """Progress outside 0-100 returns an error."""
    result_str = await executor.execute("update_work_package_progress", {
        "work_package_id": 1,
        "progress": 150,
    })
    result = json.loads(result_str)
    assert "error" in result
    assert "0-100" in result["error"]


@pytest.mark.asyncio
async def test_add_bitable_field_requires_technical_approval(executor, tool_dependencies):
    """Bitable schema changes must fail closed without explicit approval context."""
    mock_bitable = tool_dependencies["bitable"]

    result_str = await executor.execute(
        "add_bitable_field",
        {"field_name": "New Field", "field_type": 1},
        context={"user_id": "user1"},
    )

    result = json.loads(result_str)
    assert "error" in result
    assert "技术审批" in result["error"]
    mock_bitable.create_field.assert_not_awaited()
    approval_gate = tool_dependencies["approval_gate"]
    approval_gate.ensure_approved_for_sensitive_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_bitable_field_allows_explicit_technical_approval(
    executor, tool_dependencies
):
    """Approved control-plane contexts may execute the schema mutation."""
    mock_bitable = tool_dependencies["bitable"]
    mock_bitable.create_field = AsyncMock(return_value={"field_id": "fld_1"})

    result_str = await executor.execute(
        "add_bitable_field",
        {"field_name": "New Field", "field_type": 1, "table_id": "tbl_1"},
        context={
            "user_id": "operator",
            "control_plane_approval_id": "appr_schema_1",
        },
    )

    result = json.loads(result_str)
    assert result["success"] is True
    assert result["field_id"] == "fld_1"
    mock_bitable.create_field.assert_awaited_once_with(
        "New Field",
        1,
        table_id="tbl_1",
    )
    approval_gate = tool_dependencies["approval_gate"]
    approval_gate.ensure_approved_for_sensitive_action.assert_awaited_once_with(
        "appr_schema_1",
    )


@pytest.mark.asyncio
async def test_add_bitable_field_accepts_tool_input_approval_id(
    executor, tool_dependencies
):
    """Tool input may carry the control-plane approval id."""
    mock_bitable = tool_dependencies["bitable"]
    mock_bitable.create_field = AsyncMock(return_value={"field_id": "fld_1"})

    result_str = await executor.execute(
        "add_bitable_field",
        {
            "field_name": "New Field",
            "field_type": 1,
            "table_id": "tbl_1",
            "approval_id": "appr_schema_2",
        },
        context={"user_id": "operator"},
    )

    result = json.loads(result_str)
    assert result["success"] is True
    approval_gate = tool_dependencies["approval_gate"]
    approval_gate.ensure_approved_for_sensitive_action.assert_awaited_once_with(
        "appr_schema_2",
    )


@pytest.mark.asyncio
async def test_add_bitable_field_rejects_unapproved_control_plane_id(
    executor, tool_dependencies
):
    """Rejected or pending control-plane approvals fail closed."""
    mock_bitable = tool_dependencies["bitable"]
    tool_dependencies["approval_gate"].ensure_approved_for_sensitive_action = AsyncMock(
        side_effect=PermissionError("approval_required"),
    )

    result_str = await executor.execute(
        "add_bitable_field",
        {"field_name": "New Field", "field_type": 1, "approval_id": "appr_pending"},
        context={"user_id": "operator"},
    )

    result = json.loads(result_str)
    assert "error" in result
    assert "技术审批" in result["error"]
    mock_bitable.create_field.assert_not_awaited()
    approval_gate = tool_dependencies["approval_gate"]
    approval_gate.ensure_approved_for_sensitive_action.assert_awaited_once_with(
        "appr_pending",
    )


@pytest.mark.asyncio
async def test_update_progress_rejects_negative_range(executor):
    """Negative progress values return an error."""

    result_str = await executor.execute("update_work_package_progress", {
        "work_package_id": 1,
        "progress": -5,
    })
    result = json.loads(result_str)
    assert "error" in result
    assert "0-100" in result["error"]


@pytest.mark.asyncio
async def test_list_bitable_records_uses_injected_primary_table_id(
    executor,
    tool_dependencies,
):
    """list_bitable_records annotates records with the injected primary table ID."""
    mock_bitable = tool_dependencies["bitable"]
    mock_bitable.list_records = AsyncMock(
        return_value={"items": [{"record_id": "rec_1", "fields": {"Name": "Task"}}]}
    )

    result_str = await executor.execute("list_bitable_records", {"limit": 5})

    result = json.loads(result_str)
    assert result["records"][0]["table_id"] == "task-table"
    mock_bitable.list_records.assert_awaited_once_with(page_size=5)


@pytest.mark.asyncio
async def test_list_member_records_uses_injected_member_table_config(
    executor,
    tool_dependencies,
):
    """list_member_records uses the injected app token and member table ID."""
    mock_bitable = tool_dependencies["bitable"]
    mock_bitable.list_records = AsyncMock(
        return_value={"items": [{"record_id": "rec_member", "fields": {"Name": "Alice"}}]}
    )

    result_str = await executor.execute("list_member_records", {"limit": 3})

    result = json.loads(result_str)
    assert result["records"][0]["table_id"] == "member-table"
    mock_bitable.list_records.assert_awaited_once_with(
        app_token="app-token",
        table_id="member-table",
        page_size=3,
    )


@pytest.mark.asyncio
async def test_query_pm_table_uses_injected_report_table_config(
    executor,
    tool_dependencies,
):
    """query_pm_table uses injected table IDs for PM side tables."""
    mock_bitable = tool_dependencies["bitable"]
    mock_bitable.list_records = AsyncMock(
        return_value={"items": [{"record_id": "rec_report", "fields": {"Week": "W18"}}]}
    )

    result_str = await executor.execute(
        "query_pm_table",
        {"table_name": "weekly_report", "limit": 2},
    )

    result = json.loads(result_str)
    assert result["table"] == "weekly_report"
    assert result["records"][0]["table_id"] == "report-table"
    mock_bitable.list_records.assert_awaited_once_with(
        app_token="app-token",
        table_id="report-table",
        page_size=2,
    )


@pytest.mark.asyncio
async def test_failed_bitable_card_delivery_does_not_activate_approval(
    executor, tool_dependencies
):
    """A card delivery error leaves no pending proposal."""
    store = tool_dependencies["pending_bitable_store"]
    messenger = tool_dependencies["messenger"]
    messenger.send_message.side_effect = TimeoutError("Private request details")

    result = json.loads(await executor.execute(
        "propose_bitable_update",
        {"record_id": "rec_1", "fields": {"状态": "已完成"}},
        context={"user_id": "ou_1"},
    ))

    messenger.send_message.assert_awaited_once()
    store.save.assert_not_awaited()
    tool_dependencies["bitable"].update_record.assert_not_awaited()
    assert "error" in result
    assert "Private request details" not in result["error"]
    assert "card_sent" not in result


@pytest.mark.asyncio
async def test_oversized_bitable_proposal_never_sends_or_activates_a_truncated_card(
    executor, tool_dependencies
):
    """The Feishu card must show the whole proposal before it can be approved."""
    store = tool_dependencies["pending_bitable_store"]

    result = json.loads(await executor.execute(
        "propose_bitable_update",
        {"record_id": "rec_1", "fields": {"状态": "完" * CARD_SIZE_LIMIT}},
        context={"user_id": "ou_1"},
    ))

    tool_dependencies["messenger"].send_message.assert_not_awaited()
    store.save.assert_not_awaited()
    assert "error" in result
    assert "card_sent" not in result


@pytest.fixture
def bitable_proposal(executor, tool_dependencies, monkeypatch):
    from agents.chat_agent.core import ops_logger

    store = tool_dependencies["pending_bitable_store"]
    monkeypatch.setattr(ops_logger, "_operation_log_store", AsyncMock())
    send_message = tool_dependencies["messenger"].send_message
    send_message.return_value = "msg_reviewed"

    async def propose(operation, fields):
        arguments = {"fields": fields}
        if operation == "update":
            arguments["record_id"] = "rec_reviewed"
        result = await executor.execute(
            f"propose_bitable_{operation}", arguments, context={"user_id": "ou_proposer"}
        )
        return json.loads(result)

    return propose, send_message, store.save


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize(
    "first, second",
    [
        (
            {"Assignee": [{"id": "ou_alex_1", "name": "Alex"}]},
            {"Assignee": [{"id": "ou_alex_2", "name": "Alex"}]},
        ),
        ({"Due": 1709251200000}, {"Due": 1709251200001}),
        ({"Score": 42}, {"Score": "42"}),
        ({"Note": "Ready\n- Priority: Urgent"}, {"Note": "Ready", "Priority": "Urgent"}),
    ],
    ids=["assignee-identity", "timestamp-precision", "number-type", "field-boundary"],
)
async def test_bitable_proposals_show_distinct_reviewed_values(
    bitable_proposal, operation, first, second
):
    propose, send_message, save = bitable_proposal
    for fields in (first, second):
        assert (await propose(operation, fields))["card_sent"] is True

    assert save.await_count == 2
    cards = [json.loads(call.kwargs["content"]) for call in send_message.await_args_list]
    assert len(cards) == 2
    for card in cards:
        for element in card["elements"]:
            for button in element.get("actions", []):
                button["value"].pop("action_id")

    assert cards[0] != cards[1]
    visible_text = [
        [element["text"]["content"] for element in card["elements"] if "text" in element]
        for card in cards
    ]
    assert visible_text[0] != visible_text[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "update"])
@pytest.mark.parametrize(
    "fields, approved_fields",
    [
        pytest.param({"Note": None}, None, id="null-only"),
        pytest.param({"Link": [{"record_ids": []}]}, None, id="discarded-link-only"),
        pytest.param(
            {"Link": {"link": "https://example.test/task", "text": None}},
            None,
            id="null-in-object",
        ),
        pytest.param({"Tags": ["Ready", None]}, None, id="null-in-array"),
        pytest.param({"Details": [{"Tags": [None]}]}, None, id="null-in-mixed-containers"),
        pytest.param(
            {"Note": None, "Active": False, "Rank": 0, "Watchers": [], "Text": "null"},
            {"Active": False, "Rank": 0, "Watchers": [], "Text": "null"},
            id="effective-falsy-values",
        ),
    ],
)
async def test_bitable_proposals_require_valid_effective_fields(
    bitable_proposal, operation, fields, approved_fields
):
    propose, send_message, save = bitable_proposal

    result = await propose(operation, fields)

    if approved_fields is None:
        assert (send_message.await_count, save.await_count) == (0, 0)
        assert "error" in result
        assert not result.get("card_sent")
    else:
        assert result["card_sent"] is True
        send_message.assert_awaited_once()
        save.assert_awaited_once()
        card = json.loads(send_message.await_args.kwargs["content"])
        visible = json.loads(card["elements"][1]["text"]["content"].split("\n", 1)[1])
        proposal = save.await_args.args[1]
        for reviewed_fields in (visible, proposal.approved_fields):
            assert json.dumps(reviewed_fields, sort_keys=True) == json.dumps(
                approved_fields, sort_keys=True
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["missing", "ambiguous"])
async def test_duplex_proposal_requires_every_member_to_resolve_uniquely(
    bitable_proposal, tool_dependencies, lookup
):
    propose, send_message, save = bitable_proposal
    bitable = tool_dependencies["bitable"]
    bitable.list_fields.return_value = [{"field_name": "Assignee", "type": 21}]

    def member(record_id, open_id):
        return {"record_id": record_id, "fields": {"Member": [{"id": open_id}]}}

    rows = [member("rec_one", "ou_one")]
    if lookup == "ambiguous":
        bitable.list_records.side_effect = [
            {"items": rows, "has_more": True, "page_token": "next"},
            {"items": [member("rec_duplicate", "ou_one"), member("rec_two", "ou_two")]},
        ]
    else:
        bitable.list_records.return_value = {"items": rows}

    result = await propose("create", {"Assignee": [{"id": "ou_one"}, {"id": "ou_two"}]})

    assert "error" in result
    bitable.list_records.assert_awaited()
    send_message.assert_not_awaited()
    save.assert_not_awaited()
    bitable.create_record.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields, expect_metadata",
    [
        ({"Summary": "Reviewed", "Attachments": [{"id": "file_example"}]}, False),
        ({"Assignee": [{"id": "ou_person"}]}, True),
    ],
)
async def test_simple_bitable_proposal_preserves_values_without_member_lookup(
    bitable_proposal, tool_dependencies, fields, expect_metadata
):
    propose, send_message, save = bitable_proposal
    bitable = tool_dependencies["bitable"]

    assert (await propose("create", fields))["card_sent"] is True

    send_message.assert_awaited_once()
    save.assert_awaited_once()
    assert save.await_args.args[1].approved_fields == fields
    assert bitable.list_fields.await_count == int(expect_metadata)
    bitable.list_records.assert_not_awaited()
