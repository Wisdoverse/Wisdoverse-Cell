"""Exercise Bitable proposals and decisions against disposable Redis."""

import asyncio
import json
import os
from dataclasses import dataclass, field, replace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from agents.chat_agent.adapters.pending_bitable_store import RedisPendingBitableStore
from agents.chat_agent.api import bitable as bitable_api
from agents.chat_agent.core import card_ports, ops_logger, tools
from agents.chat_agent.service.config_factory import build_chat_agent_core_config
from shared.config import settings
from shared.core import BitableTablePort, FeishuMessengerPort
from shared.infra.denial_tracker import DenialTracker
from shared.integrations.feishu.cards.tools import FeishuToolCardRenderer

DEFAULT_TABLE = "tbl-default"
EXPLICIT_TABLE = "tbl-explicit"
RECORD = "rec-reviewed"
CREATED_RECORD = "rec-created"
FIELDS = {"Summary": "Reviewed draft"}
pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


@dataclass
class ApprovalFlow:
    operation: str
    client: AsyncClient
    redis: Redis
    bitable: AsyncMock
    messenger: AsyncMock
    audit: AsyncMock
    denial: AsyncMock
    owner: str = field(default_factory=lambda: f"test-owner-{uuid4().hex}")
    pending_keys: list[str] = field(default_factory=list)

    @property
    def write(self):
        return getattr(self.bitable, f"{self.operation}_record")

    @property
    def decision_audits(self):
        return [
            entry
            for call in self.audit.record.await_args_list
            if not (entry := call.kwargs["entry"]).action.startswith("propose_")
        ]

    async def propose(self, table_id=EXPLICIT_TABLE, *, fields=None):
        arguments = {"fields": FIELDS if fields is None else fields}
        if table_id:
            arguments["table_id"] = table_id
        if self.operation == "update":
            arguments["record_id"] = RECORD
        result = await tools.ToolExecutor.execute(
            f"propose_bitable_{self.operation}", arguments, {"user_id": self.owner}
        )
        assert json.loads(result).get("card_sent") is True
        self.messenger.send_message.assert_awaited_once()
        message = self.messenger.send_message.await_args.kwargs
        assert message["msg_type"] == "interactive"
        card = json.loads(message["content"])
        actions = {
            value["action"]: value
            for element in card["elements"]
            if element["tag"] == "action"
            for button in element["actions"]
            if (value := button.get("value"))
        }
        confirm = actions[f"confirm_bitable_{self.operation}"]
        reject = actions[f"reject_bitable_{self.operation}"]
        action_id = confirm["action_id"]
        assert UUID(action_id).version == 4
        key = f"pending_op:{action_id}"
        self.pending_keys.append(key)
        assert await self.redis.ttl(key) > 0
        self.assert_no_decision()
        return action_id, reject, card

    async def decide(self, decision, action_id, *, operation=None, **values):
        operation = operation or self.operation
        payload = {"user_id": self.owner, **values}
        if action_id is not None:
            payload["action_id"] = action_id
        route = "create" if operation == "create" else "confirm"
        if decision == "reject":
            route = "reject"
            payload["action_type"] = operation
        response = await self.client.post(f"/api/bitable/{route}", json=payload)
        await asyncio.sleep(0)
        assert response.status_code < 500
        return response

    def assert_no_provider_write(self):
        self.bitable.create_record.assert_not_awaited()
        self.bitable.update_record.assert_not_awaited()

    def assert_no_decision(self):
        self.assert_no_provider_write()
        self.denial.record_denial.assert_not_awaited()
        assert not {entry.result for entry in self.decision_audits} & {"success", "rejected"}


@pytest.fixture
def member_table():
    return ""


@pytest.fixture(params=["create", "update"])
async def flow(request, monkeypatch, member_table):
    redis_url = os.environ.get("TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("TEST_REDIS_URL must provide disposable Redis")

    monkeypatch.setattr(settings, "feishu_bitable_table_id", DEFAULT_TABLE)
    monkeypatch.setattr(settings, "feishu_bitable_member_table_id", member_table)
    bitable = AsyncMock(spec=BitableTablePort)
    bitable.create_record.return_value = CREATED_RECORD
    bitable.update_record.return_value = True
    messenger = AsyncMock(spec=FeishuMessengerPort)
    audit = AsyncMock(spec=ops_logger.CardOperationLogStore)
    denial = AsyncMock(spec=DenialTracker)
    unused = AsyncMock()
    renderer = FeishuToolCardRenderer()
    config = replace(build_chat_agent_core_config(), redis_url=redis_url)
    monkeypatch.setattr(bitable_api, "bitable_service", bitable)
    monkeypatch.setattr(bitable_api, "get_denial_tracker", lambda: denial)
    monkeypatch.setattr(card_ports, "_tool_card_renderer", renderer)
    monkeypatch.setattr(ops_logger, "_operation_log_store", audit)

    app = FastAPI()
    app.include_router(bitable_api.router)
    async with (
        Redis.from_url(redis_url, decode_responses=True) as redis,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://chat-agent.test") as client,
    ):
        dependencies = tools.ToolDependencies(
            op_client=unused,
            bitable=bitable,
            messenger=messenger,
            contact_lookup=unused,
            card_renderer=renderer,
            event_publisher=unused,
            card_operation_store=unused,
            daily_progress_store=unused,
            pending_bitable_store=RedisPendingBitableStore(redis),
            config=config,
        )
        monkeypatch.setattr(tools, "_tool_dependencies", dependencies)
        approval = ApprovalFlow(request.param, client, redis, bitable, messenger, audit, denial)
        try:
            yield approval
        finally:
            if approval.pending_keys:
                await redis.delete(*approval.pending_keys)


async def test_proposal_displays_target_and_binds_both_buttons(flow):
    action_id, reject, card = await flow.propose(table_id="")

    assert reject.get("action_id") == action_id
    assert DEFAULT_TABLE in json.dumps(card)


@pytest.mark.parametrize("table_id", [EXPLICIT_TABLE, ""], ids=["explicit", "default"])
async def test_confirmation_uses_reviewed_data(flow, monkeypatch, table_id):
    action_id, _, _ = await flow.propose(table_id=table_id)
    target = table_id or DEFAULT_TABLE
    monkeypatch.setattr(settings, "feishu_bitable_table_id", "tbl-changed-default")
    callback = {"fields": {"Summary": "Different draft"}, "table_id": "tbl-callback"}
    if flow.operation == "update":
        callback["record_id"] = "rec-callback"

    assert (await flow.decide("confirm", action_id, **callback)).is_success

    args = (FIELDS,) if flow.operation == "create" else (RECORD, FIELDS)
    flow.write.assert_awaited_once_with(*args, table_id=target)
    [entry] = flow.decision_audits
    assert (entry.result, entry.user_id, entry.table_id) == ("success", flow.owner, target)
    assert entry.record_id == (CREATED_RECORD if flow.operation == "create" else RECORD)
    assert json.loads(entry.fields_snapshot) == FIELDS


@pytest.mark.parametrize("member_table", ["tbl-members"])
async def test_confirmation_writes_the_duplex_record_shown_on_the_card(flow, member_table):
    field_name = "Assignees"
    open_id = "ou_reviewed_assignee"
    reviewed_record = "rec_when_reviewed"
    remapped_record = "rec_after_remap"
    flow.bitable.list_fields.return_value = [{"field_name": field_name, "type": 21}]

    def members(record_id):
        return {"items": [{"record_id": record_id, "fields": {"Member": [{"id": open_id}]}}]}

    flow.bitable.list_records.return_value = members(reviewed_record)
    action_id, _, card = await flow.propose(fields={field_name: [{"id": open_id}]})
    visible_fields = next(
        json.loads(content[content.index("\n{") + 1 :])
        for element in card["elements"]
        if "\n{" in (content := element.get("text", {}).get("content", ""))
    )
    reads = (flow.bitable.list_fields.await_count, flow.bitable.list_records.await_count)
    flow.bitable.list_records.return_value = members(remapped_record)

    await flow.decide("confirm", action_id, user_id="test-other-operator")
    flow.assert_no_decision()
    assert (flow.bitable.list_fields.await_count, flow.bitable.list_records.await_count) == reads

    assert (await flow.decide("confirm", action_id)).is_success
    flow.write.assert_awaited_once()
    expected_fields = {field_name: [reviewed_record]}
    assert (visible_fields, flow.write.await_args.args[-1]) == (expected_fields, expected_fields)
    assert reads == (1, 1)
    flow.bitable.list_fields.assert_awaited_once()
    flow.bitable.list_records.assert_awaited_once()
    assert flow.bitable.list_records.await_args.kwargs["table_id"] == member_table


@pytest.mark.parametrize("decision", ["confirm", "reject"])
@pytest.mark.parametrize("mismatch", ["owner", "operation", "missing-id", "empty-owner"])
async def test_unmatched_decision_preserves_pending_approval(flow, decision, mismatch):
    action_id, _, _ = await flow.propose()
    callback = {"fields": FIELDS, "table_id": EXPLICIT_TABLE}
    operation = flow.operation
    if mismatch == "owner":
        callback["user_id"] = "test-other-operator"
    elif mismatch == "empty-owner":
        callback["user_id"] = ""
    elif mismatch == "operation":
        operation = "update" if operation == "create" else "create"
    if operation == "update":
        callback["record_id"] = RECORD

    await flow.decide(
        decision, None if mismatch == "missing-id" else action_id, operation=operation, **callback
    )

    flow.assert_no_decision()
    assert (await flow.decide("confirm", action_id)).is_success
    flow.write.assert_awaited_once()


async def test_rejection_revokes_pending_approval(flow):
    action_id, _, _ = await flow.propose()

    assert (await flow.decide("reject", action_id)).is_success
    await flow.decide("confirm", action_id)
    await flow.decide("reject", action_id)

    flow.assert_no_provider_write()
    flow.denial.record_denial.assert_awaited_once()
    denial = flow.denial.record_denial.await_args.kwargs
    assert (denial["user_id"], denial["action_type"], denial["table_id"]) == (
        flow.owner,
        flow.operation,
        EXPLICIT_TABLE,
    )
    [entry] = [entry for entry in flow.decision_audits if entry.result == "rejected"]
    assert json.loads(entry.fields_snapshot) == FIELDS
    assert entry.table_id == EXPLICIT_TABLE
    if flow.operation == "update":
        assert entry.record_id == RECORD


@pytest.mark.parametrize("second_decision", ["confirm", "reject"])
async def test_competing_decisions_take_effect_once(flow, second_decision):
    action_id, _, _ = await flow.propose()

    await asyncio.gather(flow.decide("confirm", action_id), flow.decide(second_decision, action_id))
    await flow.decide("confirm", action_id)

    assert flow.write.await_count + flow.denial.record_denial.await_count == 1
    assert (
        len([entry for entry in flow.decision_audits if entry.result in {"success", "rejected"}])
        == 1
    )


async def test_provider_timeout_does_not_restore_approval(flow):
    action_id, _, _ = await flow.propose()
    flow.write.side_effect = TimeoutError("Synthetic provider timeout")

    await flow.decide("confirm", action_id)
    await flow.decide("confirm", action_id)

    flow.write.assert_awaited_once()
    assert [entry.result for entry in flow.decision_audits].count("failed") == 1
    flow.denial.record_denial.assert_not_awaited()


async def test_expired_proposal_cannot_be_confirmed_or_rejected(flow):
    action_id, _, _ = await flow.propose()
    assert await flow.redis.pexpire(f"pending_op:{action_id}", 0)

    await flow.decide("confirm", action_id)
    await flow.decide("reject", action_id)

    flow.assert_no_decision()
