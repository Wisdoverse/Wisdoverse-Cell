"""Feishu card renderer adapter for user-interaction tools."""

from __future__ import annotations

import json
from typing import Any

from shared.integrations.feishu.cards.builder import CARD_SIZE_LIMIT, CardBuilder


def _build_confirmation_card(builder: CardBuilder) -> dict[str, Any] | None:
    card = builder.build()
    if len(json.dumps(card, ensure_ascii=False).encode("utf-8")) > CARD_SIZE_LIMIT:
        return None
    return card

_MAX_REPLY_BYTES = 4096


class FeishuToolCardRenderer:
    """Render tool confirmation cards using Feishu's interactive-card schema."""

    def build_bitable_update_confirmation(
        self,
        *,
        title: str,
        record_id: str,
        table_id: str,
        field_lines: str,
        action_id: str,
        is_group_chat: bool,
    ) -> dict[str, Any] | None:
        action_value = {
            "action": "confirm_bitable_update",
            "action_id": action_id,
        }
        summary = f"修改内容：\n{field_lines}"
        if title:
            summary = f"{title}\n\n{summary}"
        builder = (
            CardBuilder()
            .set_header("📝 表格修改确认", template="orange")
            .add_plain_text(f"表格 ID：{table_id}\n记录 ID：{record_id}")
            .add_plain_text(summary)
            .add_divider()
            .add_action_buttons(
                [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "✓ 确认修改"},
                        "type": "primary",
                        "value": action_value,
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "✗ 取消"},
                        "type": "danger",
                        "value": {
                            "action": "reject_bitable_update",
                            "action_id": action_id,
                        },
                    },
                ]
            )
        )
        if is_group_chat:
            builder.add_note("仅提议人可操作此卡片")
        builder.add_note("点击按钮确认或取消此修改")
        return _build_confirmation_card(builder)

    def build_bitable_create_confirmation(
        self,
        *,
        table_id: str,
        field_lines: str,
        action_id: str,
        is_group_chat: bool,
    ) -> dict[str, Any] | None:
        action_value = {
            "action": "confirm_bitable_create",
            "action_id": action_id,
        }
        builder = (
            CardBuilder()
            .set_header("📋 新建任务确认", template="blue")
            .add_plain_text(f"表格 ID：{table_id}")
            .add_plain_text(f"新任务内容：\n{field_lines}")
            .add_divider()
            .add_action_buttons(
                [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "✓ 确认创建"},
                        "type": "primary",
                        "value": action_value,
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "✗ 取消"},
                        "type": "danger",
                        "value": {
                            "action": "reject_bitable_create",
                            "action_id": action_id,
                        },
                    },
                ]
            )
        )
        if is_group_chat:
            builder.add_note("仅提议人可操作此卡片")
        builder.add_note("点击按钮确认或取消创建")
        return _build_confirmation_card(builder)

    def build_bitable_operation_unavailable(self) -> dict[str, Any]:
        return (
            CardBuilder()
            .set_header("⚠️ 无法处理此审批", template="red")
            .add_markdown("审批可能已处理、已过期或暂不可用。请先查看表格和原审批卡片。")
            .build()
        )

    def build_bitable_update_success(
        self,
        *,
        record_id: str,
        field_lines: str,
    ) -> dict[str, Any]:
        return (
            CardBuilder()
            .set_header("✅ 表格已更新", template="green")
            .add_markdown(f"**记录 ID**: `{record_id}`")
            .add_plain_text(f"已修改内容：\n{field_lines}")
            .add_note("修改已生效")
            .build()
        )

    def build_bitable_update_failure(self, *, record_id: str) -> dict[str, Any]:
        return (
            CardBuilder()
            .set_header("⚠️ 更新结果未确认", template="red")
            .add_markdown(f"无法确认记录 `{record_id}` 是否已更新。请先查看表格。")
            .build()
        )

    def build_bitable_create_success(
        self,
        *,
        record_id: str,
        field_lines: str,
    ) -> dict[str, Any]:
        return (
            CardBuilder()
            .set_header("✅ 任务已创建", template="green")
            .add_markdown(f"**记录 ID**: `{record_id}`")
            .add_plain_text(f"任务内容：\n{field_lines}")
            .add_note("已写入飞书表格")
            .build()
        )

    def build_bitable_create_failure(self) -> dict[str, Any]:
        return (
            CardBuilder()
            .set_header("⚠️ 创建结果未确认", template="red")
            .add_markdown("无法确认记录是否已创建。请先查看表格。")
            .build()
        )

    def build_bitable_rejection(self, *, action_type: str) -> dict[str, Any]:
        if action_type == "create":
            title = "🚫 已取消创建"
            text = "用户已取消此次任务创建。"
        else:
            title = "🚫 已取消修改"
            text = "用户已取消此次表格修改。"
        return CardBuilder().set_header(title, template="grey").add_markdown(text).build()

    def build_ai_reply_card(self, *, reply: str, elapsed: float) -> dict[str, Any]:
        encoded = reply[:_MAX_REPLY_BYTES].encode("utf-8")
        text = encoded[:_MAX_REPLY_BYTES].decode("utf-8", errors="ignore")
        builder = CardBuilder().set_header("🤖 项目经理", template="blue").add_plain_text(text)
        builder.config["enable_forward"] = False
        return builder.build()
