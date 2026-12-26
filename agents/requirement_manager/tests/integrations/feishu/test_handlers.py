"""Tests for Feishu card, bot, and event handlers.

Uses shared fixtures from conftest: mock_feishu_client, mock_requirement_agent,
MockIngestResult, make_card_action.
"""

import json
from hashlib import sha256
from importlib import import_module
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from structlog import wrap_logger
from structlog.testing import LogCapture

from agents.requirement_manager.integrations.feishu import card as card_module
from agents.requirement_manager.integrations.feishu.bot import BotHandler
from agents.requirement_manager.integrations.feishu.card import CardHandler
from agents.requirement_manager.integrations.feishu.event import EventHandler
from agents.requirement_manager.integrations.feishu.router import router
from shared.infra.agent_client import PMAgentClient
from shared.integrations.feishu.client import FeishuClient

from .conftest import MockIngestResult, MockPRDResult, make_card_action, make_feishu_event

# ──────────────────────────────────────────────
# CardHandler
# ──────────────────────────────────────────────


class TestCardHandler:
    """Tests for CardHandler.handle_action and internal helpers."""

    @pytest.fixture
    def handler(self, mock_feishu_client, mock_requirement_agent):
        return CardHandler(mock_feishu_client, mock_requirement_agent)

    # ── action dispatch: parametrized confirm / reject / view_detail / list_confirm / list_reject ──

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "action_type, toast_type",
        [
            pytest.param("confirm_requirement", "success", id="confirm"),
            pytest.param("reject_requirement", "success", id="reject"),
            pytest.param("view_detail", "success", id="view_detail"),
            pytest.param("list_confirm_requirement", "success", id="list_confirm"),
            pytest.param("list_reject_requirement", "success", id="list_reject"),
        ],
    )
    async def test_handle_action__dispatch_action__returns_correct_toast(
        self, handler, action_type, toast_type
    ):
        data = make_card_action(
            action_type=action_type,
            req_id="req_123",
            extra={"page": 1, "chat_id": "oc_chat"},
        )
        result = await handler.handle_action(data)

        assert result["toast"]["type"] == toast_type

    # ── batch operations ──

    @pytest.mark.asyncio
    async def test_handle_action__batch_confirm_all__returns_success_toast(
        self, handler, mock_requirement_agent
    ):
        data = make_card_action(
            action_type="batch_confirm_all",
            req_id="",
            extra={"req_ids": ["req_1", "req_2", "req_3"]},
        )
        result = await handler.handle_action(data)

        assert result["toast"] == {"type": "success", "content": "已确认 3 个需求"}
        assert "card" in result
        mock_requirement_agent.batch_confirm_requirements.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_handle_action__batch_reject_all__returns_success_toast(
        self, handler, mock_requirement_agent
    ):
        data = make_card_action(
            action_type="batch_reject_all",
            req_id="",
            extra={"req_ids": ["req_1", "req_2"], "reason": "out of scope"},
        )
        result = await handler.handle_action(data)

        assert result["toast"] == {"type": "success", "content": "已拒绝 2 个需求"}
        assert "card" in result
        mock_requirement_agent.batch_reject_requirements.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_handle_action__batch_confirm_empty_ids__returns_error_toast(
        self, handler, mock_requirement_agent
    ):
        data = make_card_action(
            action_type="batch_confirm_all",
            req_id="",
            extra={"req_ids": []},
        )
        result = await handler.handle_action(data)

        assert result["toast"]["type"] == "error"
        assert "没有需要确认的需求" in result["toast"]["content"]
        mock_requirement_agent.batch_confirm_requirements.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_handle_action__batch_reject_empty_ids__returns_error_toast(
        self, handler, mock_requirement_agent
    ):
        data = make_card_action(
            action_type="batch_reject_all",
            req_id="",
            extra={"req_ids": []},
        )
        result = await handler.handle_action(data)

        assert result["toast"]["type"] == "error"
        assert "没有需要拒绝的需求" in result["toast"]["content"]
        mock_requirement_agent.batch_reject_requirements.assert_not_awaited()

    # ── pagination ──

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "action_type, page",
        [
            pytest.param("list_prev_page", 1, id="prev_page"),
            pytest.param("list_next_page", 3, id="next_page"),
        ],
    )
    async def test_handle_action__pagination__returns_card_only(
        self, handler, mock_requirement_agent, action_type, page
    ):
        data = make_card_action(
            action_type=action_type,
            req_id="",
            extra={"page": page, "chat_id": "oc_chat"},
        )
        result = await handler.handle_action(data)

        assert "card" in result
        assert "toast" not in result
        mock_requirement_agent.list_pending_requirements.assert_awaited_once_with(
            page=page, page_size=5
        )

    # ── unknown action ──

    @pytest.mark.asyncio
    async def test_handle_action__unknown_action__returns_info_toast(self, handler):
        data = make_card_action(action_type="do_something_weird", req_id="req_123")
        result = await handler.handle_action(data)

        assert result["toast"]["type"] == "info"
        assert "未知操作" in result["toast"]["content"]

    # ── exception handling ──

    @pytest.mark.asyncio
    async def test_handle_action__handler_raises__returns_error_toast(
        self, handler, mock_requirement_agent
    ):
        mock_requirement_agent.confirm_requirement.side_effect = RuntimeError("db down")

        data = make_card_action(action_type="confirm_requirement", req_id="req_123")
        result = await handler.handle_action(data)

        assert result["toast"]["type"] == "error"
        assert result["toast"]["content"] == "操作失败，请稍后重试"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("decision", ["approve", "reject"])
    @pytest.mark.parametrize("proposal", [{"proposal_id": "Proposal-Mixed_Case"}, {"proposal_id": ""}, {}])
    async def test_decomposition_decision_forwards_proposal_and_operator(
        self, handler, decision, proposal
    ):
        handler.pm_client = PMAgentClient("http://pjm-agent")
        data = make_card_action(
            action_type=f"{decision}_decomposition",
            req_id="",
            extra={"wp_id": "123", "reject_reason": "Old reason", **proposal},
        )
        data["action"]["form_value"] = {"reject_reason": "Review reason"}
        if not proposal:
            data["open_id"] = data.pop("operator")["open_id"]
        response = httpx.Response(
            200,
            json={"success": True, "wp_id": 123, "action": decision, "task_count": 1},
            request=httpx.Request("POST", "http://pjm-agent"),
        )

        with patch("httpx.AsyncClient.post", return_value=response) as post:
            result = await handler.handle_action(data)

        post.assert_awaited_once()
        expected_body = {"operator": "ou_operator_001", **proposal}
        if decision == "reject":
            expected_body["reason"] = "Review reason"
        assert post.await_args.args == (f"http://pjm-agent/api/v1/pm/decompose/123/{decision}",)
        assert post.await_args.kwargs["json"] == expected_body
        assert result["toast"]["type"] == "success"
        handler.client.get_user_info.assert_not_called()
        card = str(result["card"])
        expected_message = (
            "已写入 OpenProject" if decision == "approve" else "此拆解方案已被拒绝，可重新触发拆解"
        )
        assert expected_message in card
        assert "WP #123" in card
        assert "TestUser" not in card
        assert "Review reason" not in card

    @pytest.mark.asyncio
    @pytest.mark.parametrize("decision", ["approve", "reject"])
    @pytest.mark.parametrize(
        "response",
        [
            {"wp_id": 123},
            {"success": False, "wp_id": 123},
            {"success": True, "wp_id": 456},
            {"success": True, "wp_id": 123, "action": "retry"},
            [],
        ],
    )
    async def test_decomposition_decision_does_not_confirm_uncertain_result(
        self, handler, decision, response
    ):
        handler.pm_client = MagicMock()
        if isinstance(response, dict):
            response = {"action": decision, "message": "database password", **response}
        setattr(handler.pm_client, f"{decision}_decomposition", AsyncMock(return_value=response))

        result = await handler.handle_action(make_card_action(
            action_type=f"{decision}_decomposition", req_id="", extra={"wp_id": 123}
        ))

        assert result == {
            "toast": {"type": "error", "content": "无法确认拆解操作结果，请检查 PJM 和 OpenProject。"}
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("operator", "proposal_id"),
        [("", "Proposal-Mixed_Case"), ("ou_operator_001", 17)],
    )
    async def test_decomposition_decision_requires_valid_callback(self, handler, operator, proposal_id):
        handler.pm_client = MagicMock()
        handler.pm_client.approve_decomposition = AsyncMock()

        result = await handler.handle_action(make_card_action(
            action_type="approve_decomposition", req_id="", operator_open_id=operator,
            extra={"wp_id": 123, "proposal_id": proposal_id},
        ))

        assert result["toast"]["type"] == "error"
        handler.pm_client.approve_decomposition.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("decision", ["approve", "reject"])
    async def test_decomposition_decision_error_is_sanitized(self, handler, decision):
        handler.pm_client = MagicMock()
        setattr(
            handler.pm_client,
            f"{decision}_decomposition",
            AsyncMock(side_effect=RuntimeError("Traceback: database password leaked")),
        )

        with patch("agents.requirement_manager.integrations.feishu.card.logger") as logger:
            result = await handler.handle_action(make_card_action(
                action_type=f"{decision}_decomposition", req_id="", extra={"wp_id": 123}
            ))

        assert result == {
            "toast": {"type": "error", "content": "无法确认拆解操作结果，请检查 PJM 和 OpenProject。"}
        }
        assert "database password" not in str(logger.mock_calls)

    # ── missing req_id ──

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "action_type",
        [
            pytest.param("confirm_requirement", id="confirm_missing_id"),
            pytest.param("reject_requirement", id="reject_missing_id"),
            pytest.param("view_detail", id="view_detail_missing_id"),
            pytest.param("list_confirm_requirement", id="list_confirm_missing_id"),
            pytest.param("list_reject_requirement", id="list_reject_missing_id"),
        ],
    )
    async def test_handle_action__missing_req_id__returns_error_toast(self, handler, action_type):
        data = {
            "action": {"tag": "button", "value": {"action": action_type}},
            "operator": {"open_id": "ou_operator_001"},
        }
        result = await handler.handle_action(data)

        assert result["toast"]["type"] == "error"
        assert "缺少需求 ID" in result["toast"]["content"]

    # ── agent returns None ──

    @pytest.mark.asyncio
    async def test_handle_action__confirm_agent_returns_none__returns_error_toast(
        self, handler, mock_requirement_agent
    ):
        mock_requirement_agent.confirm_requirement.return_value = None

        data = make_card_action(action_type="confirm_requirement", req_id="req_123")
        result = await handler.handle_action(data)

        assert result["toast"]["type"] == "error"
        assert "需求不存在" in result["toast"]["content"]

    @pytest.mark.asyncio
    async def test_handle_action__reject_agent_returns_none__returns_error_toast(
        self, handler, mock_requirement_agent
    ):
        mock_requirement_agent.reject_requirement.return_value = None

        data = make_card_action(action_type="reject_requirement", req_id="req_123")
        result = await handler.handle_action(data)

        assert result["toast"]["type"] == "error"
        assert "需求不存在" in result["toast"]["content"]

    @pytest.mark.asyncio
    async def test_handle_action__view_detail_agent_returns_none__returns_error_toast(
        self, handler, mock_requirement_agent
    ):
        mock_requirement_agent.get_requirement.return_value = None

        data = make_card_action(action_type="view_detail", req_id="req_123")
        result = await handler.handle_action(data)

        assert result["toast"]["type"] == "error"
        assert "需求不存在" in result["toast"]["content"]

    # ── reject with form_value reason ──

    @pytest.mark.asyncio
    async def test_handle_action__reject_with_form_value_reason__uses_form_reason(
        self, handler, mock_requirement_agent
    ):
        """When form_value.reason is provided, it takes priority over action_value.reason."""
        data = make_card_action(
            action_type="reject_requirement",
            req_id="req_123",
            extra={"reason": "fallback reason"},
        )
        # Add form_value with reason
        data["action"]["form_value"] = {"reason": "form provided reason"}

        result = await handler.handle_action(data)

        assert result["toast"]["type"] == "success"
        call_kwargs = mock_requirement_agent.reject_requirement.call_args[1]
        assert call_kwargs["reason"] == "form provided reason"

    # ── view_detail with meeting data ──

    @pytest.mark.asyncio
    async def test_handle_action__view_detail_with_meeting__includes_meeting_data(
        self, handler, mock_requirement_agent
    ):
        """When requirement has source_meeting_ids, meeting data should be fetched."""
        req_mock = MagicMock()
        req_mock.id = "req_with_meeting"
        req_mock.title = "Meeting Req"
        req_mock.description = "Desc"
        req_mock.priority = "HIGH"
        req_mock.category = "Feature"
        req_mock.status = "pending"
        req_mock.source_quote = "quote"
        req_mock.source_meeting_ids = ["mtg_001"]
        mock_requirement_agent.get_requirement.return_value = req_mock

        meeting_mock = MagicMock()
        meeting_mock.id = "mtg_001"
        meeting_mock.title = "Design Review"
        meeting_mock.meeting_date = None
        meeting_mock.participants = ["Alice", "Bob"]
        mock_requirement_agent.get_meeting.return_value = meeting_mock

        data = make_card_action(action_type="view_detail", req_id="req_with_meeting")
        result = await handler.handle_action(data)

        assert result["toast"]["type"] == "success"
        assert "card" in result
        mock_requirement_agent.get_meeting.assert_awaited_once_with("mtg_001")

    # ── _get_user_name cache ──

    @pytest.mark.asyncio
    async def test_get_user_name__cache_miss__calls_api(self, handler, mock_feishu_client):
        name = await handler._get_user_name("ou_new_user")

        assert name == "TestUser"
        mock_feishu_client.get_user_info.assert_awaited_once_with("ou_new_user")

    @pytest.mark.asyncio
    async def test_get_user_name__cache_hit__skips_api(self, handler, mock_feishu_client):
        # First call populates cache
        await handler._get_user_name("ou_cached")
        mock_feishu_client.get_user_info.reset_mock()

        # Second call should use cache
        name = await handler._get_user_name("ou_cached")

        assert name == "TestUser"
        mock_feishu_client.get_user_info.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_get_user_name__api_raises__returns_unknown(self, handler, mock_feishu_client):
        mock_feishu_client.get_user_info.side_effect = RuntimeError("network error")

        name = await handler._get_user_name("ou_error_user")

        assert name == "Unknown"


class TestSignedCardDecisions:
    @pytest.fixture
    def pm_client(self):
        return MagicMock(
            approve_decomposition=AsyncMock(
                return_value={"success": True, "wp_id": 123, "action": "approve"},
            ),
            reject_decomposition=AsyncMock(
                return_value={"success": True, "wp_id": 123, "action": "reject"},
            ),
        )

    @pytest.fixture
    def post_signed_card(self, monkeypatch, mock_feishu_client, mock_requirement_agent, pm_client):
        webhook = import_module("shared.integrations.feishu.router")
        key = "encrypt_key_for_test"
        monkeypatch.setattr(webhook.settings, "feishu_encrypt_key", SecretStr(key))
        monkeypatch.setattr(webhook.settings, "feishu_verify_signature", True)
        monkeypatch.setattr(webhook.settings, "feishu_card_enabled", True)
        verifier = FeishuClient(app_id="cli_test", app_secret="secret_for_test")
        monkeypatch.setattr(webhook, "feishu_client", lambda: verifier)
        monkeypatch.setattr(
            webhook, "card_handler", CardHandler(mock_feishu_client, mock_requirement_agent, pm_client)
        )
        app = FastAPI()
        app.include_router(router)
        client = TestClient(app)

        def post(payload):
            body = json.dumps(payload).encode()
            timestamp = "1706169600"
            nonce = "nonce_abc"
            signature = sha256(f"{timestamp}{nonce}{key}".encode() + body).hexdigest()
            return client.post(
                "/api/feishu/webhook",
                content=body,
                headers={
                    "content-type": "application/json",
                    "x-lark-request-timestamp": timestamp,
                    "x-lark-request-nonce": nonce,
                    "x-lark-signature": signature,
                },
            )

        return post

    @pytest.mark.parametrize(
        "action",
        [
            "confirm_requirement", "reject_requirement",
            "list_confirm_requirement", "list_reject_requirement",
            "batch_confirm_all", "batch_reject_all",
            "approve_decomposition", "reject_decomposition",
        ],
    )
    @pytest.mark.parametrize(
        "actor",
        [
            pytest.param({}, id="missing"),
            pytest.param({"operator": {"user_id": "ou_NonOpenId"}}, id="different_id_type"),
            pytest.param({"operator": {"open_id": ""}}, id="empty"),
            pytest.param({"operator": {"open_id": 12}}, id="nonstring"),
            pytest.param({"operator": {"open_id": " \t"}}, id="blank"),
            pytest.param({"open_id": " ou_Padded "}, id="padded_legacy"),
            pytest.param({"operator": {"open_id": "anonymous"}}, id="anonymous"),
            pytest.param({"operator": {"open_id": "Unknown"}}, id="unknown"),
            pytest.param(
                {"operator": {"open_id": "ou_Reviewer"}, "open_id": "ou_reviewer"},
                id="conflicting_copies",
            ),
            pytest.param(
                {"operator": {"open_id": 12}, "open_id": "ou_Reviewer"},
                id="malformed_operator_with_legacy_id",
            ),
        ],
    )
    def test_signed_decisions_require_open_id_before_dispatch(
        self, post_signed_card, mock_feishu_client, mock_requirement_agent, pm_client, action, actor
    ):
        payload = make_card_action(
            action_type=action,
            extra={
                "req_ids": ["req_123"],
                "wp_id": 123,
                "proposal_id": "Proposal-Mixed_Case",
                "open_id": "ou_ActionValue",
            },
        )
        del payload["operator"]
        response = post_signed_card({**payload, **actor})

        assert response.status_code == 200
        assert mock_feishu_client.mock_calls == []
        assert mock_requirement_agent.mock_calls == []
        assert pm_client.mock_calls == []
        assert response.json()["toast"]["type"] == "error"
        assert "card" not in response.json()

    @pytest.mark.parametrize(
        "actor",
        [
            pytest.param({"operator": {"open_id": "ou_MixedCase"}}, id="operator"),
            pytest.param({"open_id": "ou_MixedCase"}, id="legacy_top_level"),
        ],
    )
    def test_signed_decisions_preserve_valid_open_id(
        self, post_signed_card, mock_feishu_client, mock_requirement_agent, pm_client, actor
    ):
        requirement = make_card_action(action_type="confirm_requirement")
        decomposition = make_card_action(
            action_type="approve_decomposition",
            extra={"wp_id": 123, "proposal_id": "Proposal-Mixed_Case"},
        )
        for payload in (requirement, decomposition):
            del payload["operator"]
            response = post_signed_card({**payload, **actor})
            assert response.status_code == 200
            assert response.json()["toast"]["type"] == "success"
            assert response.json()["card"]["type"] == "raw"

        mock_feishu_client.get_user_info.assert_awaited_once_with("ou_MixedCase")
        mock_requirement_agent.confirm_requirement.assert_awaited_once()
        pm_client.approve_decomposition.assert_awaited_once_with(
            wp_id=123, operator="ou_MixedCase", proposal_id="Proposal-Mixed_Case"
        )


    @pytest.mark.parametrize(
        "action, command, actor_key, toast",
        [
            ("confirm_requirement", "confirm_requirement", "confirmed_by", "需求已确认"),
            ("reject_requirement", "reject_requirement", "rejected_by", "需求已拒绝"),
            (
                "list_confirm_requirement", "confirm_requirement", "confirmed_by",
                "已确认: Test Requirement",
            ),
            (
                "list_reject_requirement", "reject_requirement", "rejected_by",
                "已拒绝: Test Requirement",
            ),
            ("batch_confirm_all", "batch_confirm_requirements", "confirmed_by", "已确认 3 个需求"),
            ("batch_reject_all", "batch_reject_requirements", "rejected_by", "已拒绝 2 个需求，1 个失败"),
        ],
    )
    @pytest.mark.parametrize("lookup_fails", [False, True], ids=["display_name", "directory_outage"])
    @pytest.mark.parametrize("identity", ["nested", "legacy", "matching"])
    def test_signed_requirements_use_open_id_for_mutations(
        self, post_signed_card, mock_feishu_client, mock_requirement_agent,
        action, command, actor_key, toast, lookup_fails, identity,
    ):
        open_id = "ou_SignedReviewer"
        if lookup_fails:
            mock_feishu_client.get_user_info.side_effect = RuntimeError("Directory unavailable")
        requirement_ids = ["Req_3", "Req_1", "Req_2"]
        payload = make_card_action(
            action_type=action,
            req_id="Req_Single",
            operator_open_id=open_id,
            extra={"req_ids": requirement_ids.copy(), "open_id": "ou_ActionValue", "reason": "Old reason"},
        )
        payload["action"]["form_value"] = {"open_id": "ou_FormValue", "reason": "Review reason"}
        if identity != "nested":
            payload["open_id"] = open_id
        if identity == "legacy":
            del payload["operator"]
        if lookup_fails:
            payload = dict(reversed(payload.items()))

        response = post_signed_card(payload)

        assert response.status_code == 200
        result = response.json()
        toast_type = "info" if action == "batch_reject_all" else "success"
        assert result["toast"] == {"type": toast_type, "content": toast}
        assert result["card"]["type"] == "raw"
        assert open_id not in response.text
        card = json.dumps(result["card"]["data"], ensure_ascii=False)
        if action.startswith("list_"):
            assert "Req 1" in card
        else:
            assert ("Unknown" if lookup_fails else "TestUser") in card

        expected = {actor_key: open_id}
        if action.startswith("batch_"):
            expected["requirement_ids"] = requirement_ids
        else:
            expected["requirement_id"] = "Req_Single"
        if actor_key == "rejected_by":
            expected["reason"] = "Review reason"
        getattr(mock_requirement_agent, command).assert_awaited_once_with(**expected)
        decisions = {
            "confirm_requirement", "reject_requirement", "batch_confirm_requirements", "batch_reject_requirements",
        }
        for other in decisions - {command}:
            getattr(mock_requirement_agent, other).assert_not_called()
        mock_feishu_client.send_card.assert_not_awaited()
        mock_feishu_client.reply_message.assert_not_awaited()

    @pytest.mark.parametrize(
        "decision, actor_key, verb",
        [
            pytest.param("confirm", "confirmed_by", "确认", id="confirm"),
            pytest.param("reject", "rejected_by", "拒绝", id="reject"),
        ],
    )
    @pytest.mark.parametrize(
        "success_count, failed_count, toast_type",
        [
            pytest.param(1, 0, "success", id="one-success"),
            pytest.param(1, 1, "info", id="two-partial"),
            pytest.param(0, 3, "error", id="three-failed"),
        ],
    )
    def test_signed_batch_card_renders_counts_without_result_rows(
        self, post_signed_card, mock_requirement_agent, monkeypatch,
        decision, actor_key, verb, success_count, failed_count, toast_type,
    ):
        open_id = "ou_SignedReviewer"
        error = "private batch error detail"
        total = success_count + failed_count
        requirement_ids = [f"req_private_batch_{index}" for index in range(total)]
        mutation = AsyncMock(return_value=[
            {
                "requirement_id": req_id,
                "success": index < success_count,
                "error": None if index < success_count else error,
            }
            for index, req_id in enumerate(requirement_ids)
        ])
        monkeypatch.setattr(mock_requirement_agent, f"batch_{decision}_requirements", mutation)
        logs = LogCapture()
        monkeypatch.setattr(card_module, "logger", wrap_logger(None, processors=[logs]))
        reason = "out of scope"
        payload = make_card_action(
            action_type=f"batch_{decision}_all",
            operator_open_id=open_id,
            extra={"req_ids": requirement_ids, "reason": reason},
        )

        response = post_signed_card(payload)

        assert response.status_code == 200
        kwargs = {actor_key: open_id, "requirement_ids": requirement_ids}
        if decision == "reject":
            kwargs["reason"] = reason
        mutation.assert_awaited_once_with(**kwargs)
        for value in (open_id, error, *requirement_ids):
            assert value not in response.text
            assert value not in str(logs.entries)

        result = response.json()
        message = f"已{verb} {success_count} 个需求"
        if failed_count:
            message += f"，{failed_count} 个失败"
        assert result["toast"] == {"type": toast_type, "content": message}
        assert result["card"]["type"] == "raw"
        card = json.dumps(result["card"]["data"], ensure_ascii=False)
        assert f"**处理结果**: {success_count}/{total} 成功" in card
        if not success_count:
            assert result["card"]["data"]["header"]["template"] == "red"
            assert "完成" not in result["card"]["data"]["header"]["title"]["content"]
        if failed_count:
            assert f"⚠️ {failed_count} 个需求处理失败" in card
        else:
            assert "个需求处理失败" not in card
        assert [
            (entry["success"], entry["failed"])
            for entry in logs.entries
            if entry["event"] == f"batch_{decision}_complete"
        ] == [(success_count, failed_count)]


# ──────────────────────────────────────────────
# BotHandler
# ──────────────────────────────────────────────


class TestBotHandler:
    """Tests for BotHandler.handle_message."""

    @pytest.fixture
    def handler(self, mock_feishu_client, mock_requirement_agent):
        return BotHandler(mock_feishu_client, mock_requirement_agent)

    # ── commands: parametrized /help, /list, /export ──

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "command",
        [
            pytest.param("/help", id="help"),
            pytest.param("/list", id="list"),
        ],
    )
    async def test_handle_message__known_command__sends_card(
        self, handler, mock_feishu_client, command
    ):
        data = make_feishu_event(content=f'{{"text": "{command}"}}')
        await handler.handle_message(data)

        mock_feishu_client.send_card.assert_awaited_once()

    # ── /unknown command ──

    @pytest.mark.asyncio
    async def test_handle_message__unknown_command__replies_error(
        self, handler, mock_feishu_client
    ):
        data = make_feishu_event(content='{"text": "/foobar"}')
        await handler.handle_message(data)

        mock_feishu_client.reply_message.assert_awaited_once()
        reply_text = mock_feishu_client.reply_message.call_args[0][1]
        assert "未知命令" in reply_text
        assert "/foobar" in reply_text

    # ── text extraction + requirement extraction ──

    @pytest.mark.asyncio
    async def test_handle_message__text_with_requirements__sends_card(
        self, handler, mock_feishu_client, mock_requirement_agent
    ):
        data = make_feishu_event(content='{"text": "我们需要一个离线录音功能"}')
        await handler.handle_message(data)

        mock_requirement_agent.ingest_meeting.assert_awaited_once()
        call_kwargs = mock_requirement_agent.ingest_meeting.call_args[1]
        assert call_kwargs == {"content": "我们需要一个离线录音功能", "source": "feishu_bot"}
        mock_feishu_client.send_card.assert_awaited_once()
        card = mock_feishu_client.send_card.await_args.kwargs
        assert card["receive_id"] == data["message"]["chat_id"]
        assert card["receive_id_type"] == "chat_id"
        mock_feishu_client.reply_message.assert_not_awaited()

    # ── extraction returns 0 requirements ──

    @pytest.mark.asyncio
    async def test_handle_message__zero_requirements__replies_no_req(
        self, handler, mock_feishu_client, mock_requirement_agent
    ):
        mock_requirement_agent.ingest_meeting.return_value = MockIngestResult(
            requirements_extracted=0,
            questions_generated=0,
            requirement_ids=[],
            requirements=[],
        )

        data = make_feishu_event(content='{"text": "今天天气不错"}')
        await handler.handle_message(data)

        mock_requirement_agent.ingest_meeting.assert_awaited_once_with(content="今天天气不错", source="feishu_bot")
        mock_feishu_client.send_card.assert_not_awaited()
        mock_feishu_client.reply_message.assert_awaited_once()
        reply_id, reply_text = mock_feishu_client.reply_message.await_args.args
        assert reply_id == data["message"]["message_id"]
        assert "未从内容中识别出需求" in reply_text

    # ── non-text message ──

    @pytest.mark.asyncio
    async def test_handle_message__non_text_message__skips(
        self, handler, mock_feishu_client, mock_requirement_agent
    ):
        data = make_feishu_event(msg_type="image", content="")
        await handler.handle_message(data)

        mock_requirement_agent.ingest_meeting.assert_not_awaited()
        mock_feishu_client.send_card.assert_not_awaited()
        mock_feishu_client.reply_message.assert_not_awaited()

    # ── empty content ──

    @pytest.mark.asyncio
    async def test_handle_message__empty_content__skips(
        self, handler, mock_feishu_client, mock_requirement_agent
    ):
        data = make_feishu_event(content='{"text": ""}')
        await handler.handle_message(data)

        mock_requirement_agent.ingest_meeting.assert_not_awaited()

    # ── extraction exception ──

    @pytest.mark.asyncio
    async def test_handle_message__extract_raises__replies_error(
        self, handler, mock_feishu_client, mock_requirement_agent
    ):
        error_text = "actor=ACTOR-SECRET-7 backend=BACKEND-SECRET-9"
        mock_requirement_agent.ingest_meeting.side_effect = RuntimeError(error_text)

        data = make_feishu_event(content='{"text": "some requirement text here"}')
        with patch("agents.requirement_manager.integrations.feishu.bot.logger") as logger:
            await handler.handle_message(data)

        mock_feishu_client.reply_message.assert_awaited_once()
        reply_text = mock_feishu_client.reply_message.call_args[0][1]
        assert "处理失败" in reply_text
        assert "ACTOR-SECRET-7" not in reply_text
        assert "BACKEND-SECRET-9" not in reply_text
        assert logger.error.call_args.args == ("bot_extraction_error",)
        assert "ACTOR-SECRET-7" not in repr(logger.error.call_args)
        assert "BACKEND-SECRET-9" not in repr(logger.error.call_args)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "content, dependency, event_name, reply_prefix",
        [
            ('{"text": "/list"}', "list_pending_requirements", "list_command_error", "获取需求列表失败"),
            ('{"text": "/export"}', "get_confirmed_requirements", "export_command_error", "导出 PRD 失败"),
        ],
        ids=["list", "export"],
    )
    async def test_handle_message__command_dependency_raises__keeps_error_private(
        self, handler, mock_feishu_client, mock_requirement_agent,
        content, dependency, event_name, reply_prefix,
    ):
        error_text = "actor=ACTOR-SECRET-7 backend=BACKEND-SECRET-9"
        getattr(mock_requirement_agent, dependency).side_effect = RuntimeError(error_text)

        with patch("agents.requirement_manager.integrations.feishu.bot.logger") as logger:
            await handler.handle_message(make_feishu_event(content=content))

        mock_feishu_client.reply_message.assert_awaited_once()
        reply_text = mock_feishu_client.reply_message.call_args.args[1]
        assert reply_text.startswith(reply_prefix)
        assert "ACTOR-SECRET-7" not in reply_text
        assert "BACKEND-SECRET-9" not in reply_text
        assert logger.error.call_args.args == (event_name,)
        assert "ACTOR-SECRET-7" not in repr(logger.error.call_args)
        assert "BACKEND-SECRET-9" not in repr(logger.error.call_args)

    # ── /export success ──

    @pytest.mark.asyncio
    async def test_handle_message__export_command__sends_prd_card(
        self, handler, mock_feishu_client, mock_requirement_agent
    ):
        mock_generator = MagicMock()
        mock_generator.generate_prd = AsyncMock(return_value=MockPRDResult())

        data = make_feishu_event(content='{"text": "/export"}')

        with patch(
            "agents.requirement_manager.core.generator.generator",
            mock_generator,
            create=True,
        ):
            await handler.handle_message(data)

        mock_requirement_agent.get_confirmed_requirements.assert_awaited_once()
        mock_feishu_client.send_card.assert_awaited_once()

    # ── /export no confirmed requirements ──

    @pytest.mark.asyncio
    async def test_handle_message__export_no_confirmed__replies_empty(
        self, handler, mock_feishu_client, mock_requirement_agent
    ):
        mock_requirement_agent.get_confirmed_requirements.return_value = []

        data = make_feishu_event(content='{"text": "/export"}')
        await handler.handle_message(data)

        mock_requirement_agent.get_confirmed_requirements.assert_awaited_once()
        mock_feishu_client.reply_message.assert_awaited_once()
        reply_text = mock_feishu_client.reply_message.call_args[0][1]
        assert "暂无已确认需求" in reply_text

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "content",
        [
            pytest.param('{"text": "/list"}', id="list"),
            pytest.param('{"text": "/export"}', id="export"),
            pytest.param('{"text": "提取这个需求"}', id="plain_text"),
        ],
    )
    @pytest.mark.parametrize(
        "sender",
        [
            pytest.param(None, id="missing"),
            pytest.param({}, id="empty_sender"),
            pytest.param({"sender_id": {"open_id": "ou_user"}}, id="missing_sender_type"),
            pytest.param({"sender_type": "user"}, id="missing_sender_id"),
            pytest.param({"sender_type": "user", "sender_id": None}, id="malformed_sender_id"),
            pytest.param({"sender_type": "user", "sender_id": {}}, id="missing_open_id"),
            pytest.param(
                {"sender_type": "user", "sender_id": {"open_id": 12}},
                id="non_string_open_id",
            ),
            pytest.param(
                {"sender_type": "user", "sender_id": {"open_id": ""}},
                id="empty_open_id",
            ),
            pytest.param(
                {"sender_type": "user", "sender_id": {"open_id": " \t"}},
                id="blank_open_id",
            ),
            pytest.param(
                {"sender_type": "user", "sender_id": {"open_id": " ou_user "}},
                id="padded_open_id",
            ),
            pytest.param(
                {"sender_type": "user", "sender_id": {"open_id": "AnOnYmOuS"}},
                id="anonymous_open_id",
            ),
            pytest.param(
                {"sender_type": "user", "sender_id": {"open_id": "UnKnOwN"}},
                id="unknown_open_id",
            ),
            pytest.param(
                {"sender_type": "bot", "sender_id": {"open_id": "ou_bot"}},
                id="bot_sender",
            ),
        ],
    )
    async def test_handle_message__invalid_sender__skips_business_processing(
        self,
        handler,
        mock_feishu_client,
        mock_requirement_agent,
        content,
        sender,
    ):
        data = make_feishu_event(content=content)
        if sender is None:
            data.pop("sender")
        else:
            data["sender"] = sender

        await handler.handle_message(data)

        mock_requirement_agent.list_pending_requirements.assert_not_awaited()
        mock_requirement_agent.get_confirmed_requirements.assert_not_awaited()
        mock_requirement_agent.ingest_meeting.assert_not_awaited()
        mock_feishu_client.send_card.assert_not_awaited()
        mock_feishu_client.reply_message.assert_not_awaited()


# ──────────────────────────────────────────────
# EventHandler
# ──────────────────────────────────────────────


class TestEventHandler:
    """Tests for EventHandler.dispatch."""

    @pytest.fixture
    def handler(self, mock_feishu_client, mock_requirement_agent):
        return EventHandler(mock_feishu_client, mock_requirement_agent)

    # ── meeting ended: extraction + card send ──

    @pytest.mark.asyncio
    async def test_dispatch__meeting_ended_with_summary__extracts_and_sends_card(
        self, handler, mock_feishu_client, mock_requirement_agent
    ):
        data = {
            "event": {
                "meeting": {
                    "meeting_id": "mtg_001",
                    "topic": "产品需求讨论",
                    "chat_id": "oc_chat_001",
                    "summary": "讨论了离线录音功能需求",
                }
            }
        }
        result = await handler.dispatch("vc.meeting.meeting_ended_v1", data)

        assert result == {"code": 0}
        mock_requirement_agent.ingest_meeting.assert_awaited_once_with(
            content="讨论了离线录音功能需求",
            source="feishu_meeting",
            title="产品需求讨论",
            source_id="mtg_001",
        )
        mock_feishu_client.send_card.assert_awaited_once()
        call_kwargs = mock_feishu_client.send_card.call_args[1]
        assert call_kwargs["receive_id"] == "oc_chat_001"
        assert call_kwargs["receive_id_type"] == "chat_id"

    # ── meeting ended: empty summary ──

    @pytest.mark.asyncio
    async def test_dispatch__meeting_ended_empty_summary__skips(
        self, handler, mock_feishu_client, mock_requirement_agent
    ):
        data = {
            "event": {
                "meeting": {
                    "meeting_id": "mtg_002",
                    "topic": "Standup",
                    "chat_id": "oc_chat_002",
                    "summary": "",
                }
            }
        }
        result = await handler.dispatch("vc.meeting.meeting_ended_v1", data)

        assert result == {"code": 0}
        mock_requirement_agent.ingest_meeting.assert_not_awaited()
        mock_feishu_client.send_card.assert_not_awaited()

    # ── calendar changed: created with keyword ──

    @pytest.mark.asyncio
    async def test_dispatch__calendar_created_with_keyword__sends_card_to_organizer(
        self, handler, mock_feishu_client
    ):
        data = {
            "event": {
                "type": "created",
                "event": {
                    "event_id": "evt_cal_001",
                    "summary": "产品需求评审会议",
                    "organizer": {
                        "user_id": "ou_organizer",
                        "display_name": "张三",
                    },
                    "start_time": {"timestamp": "1706169600"},
                    "attendees": [
                        {"display_name": "李四"},
                        {"display_name": "王五"},
                    ],
                },
            }
        }
        result = await handler.dispatch("calendar.calendar.event_changed_v4", data)

        assert result == {"code": 0}
        mock_feishu_client.send_card.assert_awaited_once()
        call_kwargs = mock_feishu_client.send_card.call_args[1]
        assert call_kwargs["receive_id"] == "ou_organizer"
        assert call_kwargs["receive_id_type"] == "user_id"

    # ── calendar changed: updated with keyword ──

    @pytest.mark.asyncio
    async def test_dispatch__calendar_updated_with_keyword__sends_card(
        self, handler, mock_feishu_client
    ):
        data = {
            "event": {
                "type": "updated",
                "event": {
                    "event_id": "evt_cal_002",
                    "summary": "PRD评审更新",
                    "organizer": {
                        "user_id": "ou_organizer_2",
                        "display_name": "李四",
                    },
                    "start_time": {"date": "2024-01-25"},
                    "attendees": [],
                },
            }
        }
        result = await handler.dispatch("calendar.calendar.event_changed_v4", data)

        assert result == {"code": 0}
        mock_feishu_client.send_card.assert_awaited_once()

    # ── calendar changed: no keyword ──

    @pytest.mark.asyncio
    async def test_dispatch__calendar_no_keyword__skips(self, handler, mock_feishu_client):
        data = {
            "event": {
                "type": "created",
                "event": {
                    "event_id": "evt_cal_003",
                    "summary": "团建活动安排",
                    "organizer": {
                        "user_id": "ou_organizer",
                        "display_name": "张三",
                    },
                    "start_time": {"timestamp": "1706169600"},
                    "attendees": [],
                },
            }
        }
        result = await handler.dispatch("calendar.calendar.event_changed_v4", data)

        assert result == {"code": 0}
        mock_feishu_client.send_card.assert_not_awaited()

    # ── calendar changed: deleted ──

    @pytest.mark.asyncio
    async def test_dispatch__calendar_deleted__skips(self, handler, mock_feishu_client):
        data = {
            "event": {
                "type": "deleted",
                "event": {
                    "event_id": "evt_cal_004",
                    "summary": "需求讨论",
                },
            }
        }
        result = await handler.dispatch("calendar.calendar.event_changed_v4", data)

        assert result == {"code": 0}
        mock_feishu_client.send_card.assert_not_awaited()

    # ── calendar changed: no organizer ──

    @pytest.mark.asyncio
    async def test_dispatch__calendar_no_organizer__skips_card_send(
        self, handler, mock_feishu_client
    ):
        data = {
            "event": {
                "type": "created",
                "event": {
                    "event_id": "evt_cal_005",
                    "summary": "需求讨论会",
                    "organizer": {},
                    "start_time": {"timestamp": "1706169600"},
                    "attendees": [],
                },
            }
        }
        result = await handler.dispatch("calendar.calendar.event_changed_v4", data)

        assert result == {"code": 0}
        mock_feishu_client.send_card.assert_not_awaited()

    # ── unknown event ──

    @pytest.mark.asyncio
    async def test_dispatch__unknown_event__returns_code_zero(self, handler):
        result = await handler.dispatch("some.unknown.event_v1", {})

        assert result == {"code": 0}

    # ── handler exception ──

    @pytest.mark.asyncio
    async def test_dispatch__handler_raises__returns_code_zero(
        self, handler, mock_requirement_agent
    ):
        mock_requirement_agent.ingest_meeting.side_effect = RuntimeError("extraction failed")

        data = {
            "event": {
                "meeting": {
                    "meeting_id": "mtg_err",
                    "topic": "Crash meeting",
                    "chat_id": "oc_chat_err",
                    "summary": "this will fail",
                }
            }
        }
        with patch("agents.requirement_manager.integrations.feishu.event.logger") as logger:
            result = await handler.dispatch("vc.meeting.meeting_ended_v1", data)

        assert result == {"code": 0}
        logged = str(logger.mock_calls)
        assert "mtg_err" not in logged
        assert "Crash meeting" not in logged
        assert "extraction failed" not in logged
