"""Tests for user-interaction Feishu card rendering adapters."""

from shared.integrations.feishu.cards.tools import (
    FeishuToolCardRenderer,
)


def test_build_bitable_update_confirmation_contains_action_id():
    card = FeishuToolCardRenderer().build_bitable_update_confirmation(
        title="Task A",
        record_id="rec_1",
        table_id="task-table",
        field_lines="- Status: Done",
        action_id="action_1",
        is_group_chat=True,
    )

    assert card["header"]["title"]["content"] == "📝 表格修改确认"
    actions = next(element["actions"] for element in card["elements"] if element["tag"] == "action")
    assert [action["value"]["action_id"] for action in actions] == ["action_1", "action_1"]
    assert "task-table" in card["elements"][0]["text"]["content"]
    assert "rec_1" in card["elements"][0]["text"]["content"]
    assert card["elements"][1]["text"]["tag"] == "plain_text"
    assert "- Status: Done" in card["elements"][1]["text"]["content"]
    assert any(el.get("tag") == "note" for el in card["elements"])


def test_build_bitable_create_confirmation_contains_action_id():
    card = FeishuToolCardRenderer().build_bitable_create_confirmation(
        table_id="task-table",
        field_lines="- Task: Write docs",
        action_id="action_2",
        is_group_chat=False,
    )

    assert card["header"]["title"]["content"] == "📋 新建任务确认"
    actions = next(element["actions"] for element in card["elements"] if element["tag"] == "action")
    assert [action["value"]["action_id"] for action in actions] == ["action_2", "action_2"]
    assert "task-table" in card["elements"][0]["text"]["content"]
    assert card["elements"][1]["text"]["tag"] == "plain_text"
    assert "- Task: Write docs" in card["elements"][1]["text"]["content"]


def test_build_bitable_update_result_cards():
    renderer = FeishuToolCardRenderer()

    success = renderer.build_bitable_update_success(
        record_id="rec_1",
        field_lines="- **Status**: Done",
    )
    failure = renderer.build_bitable_update_failure(record_id="rec_1")

    assert success["header"]["template"] == "green"
    assert "`rec_1`" in success["elements"][0]["text"]["content"]
    assert failure["header"]["template"] == "red"
    assert "rec_1" in failure["elements"][0]["text"]["content"]


def test_build_bitable_create_result_cards():
    renderer = FeishuToolCardRenderer()

    success = renderer.build_bitable_create_success(
        record_id="rec_2",
        field_lines="- **Task**: Write docs",
    )
    failure = renderer.build_bitable_create_failure()

    assert success["header"]["template"] == "green"
    assert "`rec_2`" in success["elements"][0]["text"]["content"]
    assert failure["header"]["template"] == "red"


def test_build_bitable_rejection_and_reply_cards():
    renderer = FeishuToolCardRenderer()

    rejection = renderer.build_bitable_rejection(action_type="create")
    reply = renderer.build_ai_reply_card(reply="Done", elapsed=1.2)

    assert rejection["header"]["template"] == "grey"
    assert "创建" in rejection["header"]["title"]["content"]
    assert reply["header"]["template"] == "blue"
    assert "Done" in reply["elements"][0]["text"]["content"]
