"""
Unit Tests - Bitable API (_sanitize_fields & async timeout fallback)

Tests for field sanitization logic used before writing to Feishu bitable,
and for graceful handling when bitable operations are slow.
"""
from unittest.mock import AsyncMock, patch

import pytest

from agents.chat_agent.api import bitable as bitable_api
from agents.chat_agent.api.bitable import (
    ConfirmRequest,
    CreateRequest,
    confirm_update,
    create_record,
)
from agents.chat_agent.core.bitable_operations import (
    sanitize_fields as _sanitize_fields,
)
from agents.chat_agent.core.card_ports import (
    configure_tool_card_renderer,
)
from agents.chat_agent.core.config import ChatAgentCoreConfig
from agents.chat_agent.core.domain.pending_bitable_operation import PendingBitableOperation
from shared.integrations.feishu.cards.tools import (
    FeishuToolCardRenderer,
)


@pytest.fixture(autouse=True)
def card_renderer():
    """Configure the route-level card renderer through the gateway port."""
    configure_tool_card_renderer(FeishuToolCardRenderer())
    yield
    configure_tool_card_renderer(None)

# ---------------------------------------------------------------------------
# Duplex Link format
# ---------------------------------------------------------------------------

def test_sanitize_fields_duplex_link_extracts_record_ids():
    """Duplex link format [{"record_ids": ["recXXX"]}] should be flattened."""
    fields = {
        "DRI (负责人)": [{"record_ids": ["rec_abc"], "table_id": "tbl_1"}],
    }
    result = _sanitize_fields(fields)
    assert result["DRI (负责人)"] == ["rec_abc"]


def test_sanitize_fields_duplex_link_multiple_records():
    """Multiple duplex link items should have all record_ids merged."""
    fields = {
        "关联成员": [
            {"record_ids": ["rec_a", "rec_b"]},
            {"record_ids": ["rec_c"]},
        ],
    }
    result = _sanitize_fields(fields)
    assert result["关联成员"] == ["rec_a", "rec_b", "rec_c"]


# ---------------------------------------------------------------------------
# None values
# ---------------------------------------------------------------------------

def test_sanitize_fields_skips_none_values():
    """None values should be removed from the output."""
    fields = {
        "任务(动宾短语)": "写文档",
        "优先级": None,
        "状态": "待办",
    }
    result = _sanitize_fields(fields)
    assert "优先级" not in result
    assert result["任务(动宾短语)"] == "写文档"
    assert result["状态"] == "待办"


# ---------------------------------------------------------------------------
# String-to-number conversion safety
# ---------------------------------------------------------------------------

def test_sanitize_fields_does_not_convert_strings_to_numbers():
    """Strings that look numeric must NOT be blindly converted to numbers."""
    fields = {
        "任务(动宾短语)": "123号任务",
        "状态": "42",
        "备注": "3.14",
    }
    result = _sanitize_fields(fields)
    # All values should remain as strings
    assert result["任务(动宾短语)"] == "123号任务"
    assert result["状态"] == "42"
    assert result["备注"] == "3.14"


# ---------------------------------------------------------------------------
# Passthrough for normal values
# ---------------------------------------------------------------------------

def test_sanitize_fields_passes_through_normal_values():
    """Normal scalar values should pass through unchanged."""
    fields = {
        "任务(动宾短语)": "编写测试",
        "状态": "待办",
        "优先级": "Normal",
        "计划完成日期": 1709251200000,
    }
    result = _sanitize_fields(fields)
    assert result == fields


def test_sanitize_fields_person_field_passthrough():
    """Person field with ou_ prefix should be normalized to [{"id": ...}] format."""
    fields = {
        "DRI (负责人)": [{"id": "ou_user1", "name": "Alice", "extra": True}],
    }
    result = _sanitize_fields(fields)
    assert result["DRI (负责人)"] == [{"id": "ou_user1"}]


def test_sanitize_fields_empty_dict():
    """Empty input should return empty output."""
    assert _sanitize_fields({}) == {}


@pytest.fixture
def pending_store(monkeypatch):
    store = AsyncMock()
    monkeypatch.setattr(bitable_api, "get_pending_bitable_store", lambda _: store)
    return store


@pytest.mark.asyncio
async def test_confirm_update_returns_uncertain_result_on_failure(pending_store):
    """Report a provider exception as an uncertain write."""
    pending_store.claim.return_value = PendingBitableOperation(
        operation="update",
        proposer_id="ou_1",
        table_id="task-table",
        record_id="rec_test",
        approved_fields={"状态": "已完成"},
    )
    with (
        patch.object(bitable_api, "bitable_service", new=AsyncMock()) as service,
        patch.object(bitable_api, "build_chat_agent_core_config", return_value=ChatAgentCoreConfig()),
        patch.object(bitable_api, "record_op", new_callable=AsyncMock),
    ):
        service.update_record.side_effect = TimeoutError("API timeout")
        req = ConfirmRequest(user_id="ou_1", action_id="act_1")
        result = await confirm_update(req)

        assert result["header"]["title"]["content"] == "⚠️ 更新结果未确认"
        service.update_record.assert_awaited_once_with(
            "rec_test", {"状态": "已完成"}, table_id="task-table"
        )


@pytest.mark.asyncio
async def test_create_record_returns_uncertain_result_on_failure(pending_store):
    """Report a provider exception as an uncertain write."""
    pending_store.claim.return_value = PendingBitableOperation(
        operation="create",
        proposer_id="ou_1",
        table_id="task-table",
        approved_fields={"任务": "测试任务"},
    )
    with (
        patch.object(bitable_api, "bitable_service", new=AsyncMock()) as service,
        patch.object(bitable_api, "build_chat_agent_core_config", return_value=ChatAgentCoreConfig()),
        patch.object(bitable_api, "record_op", new_callable=AsyncMock),
    ):
        service.create_record.side_effect = TimeoutError("API timeout")
        req = CreateRequest(user_id="ou_1", action_id="act_1")
        result = await create_record(req)

        assert result["header"]["title"]["content"] == "⚠️ 创建结果未确认"
        service.create_record.assert_awaited_once_with({"任务": "测试任务"}, table_id="task-table")


@pytest.mark.asyncio
async def test_confirm_update_success_returns_success_card(pending_store):
    """A successful update returns a green success card."""
    pending_store.claim.return_value = PendingBitableOperation(
        operation="update",
        proposer_id="ou_1",
        table_id="task-table",
        record_id="rec_ok",
        approved_fields={"状态": "已完成"},
    )
    with (
        patch.object(bitable_api, "bitable_service", new=AsyncMock()) as service,
        patch.object(bitable_api, "build_chat_agent_core_config", return_value=ChatAgentCoreConfig()),
        patch.object(bitable_api, "record_op", new_callable=AsyncMock),
    ):
        service.update_record.return_value = True
        req = ConfirmRequest(user_id="ou_1", action_id="act_1")
        result = await confirm_update(req)

        assert result["header"]["template"] == "green"
        service.update_record.assert_awaited_once_with(
            "rec_ok", {"状态": "已完成"}, table_id="task-table"
        )
