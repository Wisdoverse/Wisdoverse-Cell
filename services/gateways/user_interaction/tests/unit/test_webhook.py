"""
Unit Tests - Webhook dedup and Challenge verification

Tests for Redis-based message deduplication and challenge response.
"""
import asyncio
import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from redis.exceptions import ConnectionError as RedisConnectionError


class FakeReplyCardRenderer:
    def build_ai_reply_card(self, *, reply: str, elapsed: float) -> dict:
        return {"kind": "reply", "reply": reply, "elapsed": elapsed}


@pytest.fixture(autouse=True)
def mock_redis():
    """Mock the Redis client used by _is_duplicate."""
    mock_r = AsyncMock()
    with patch("services.gateways.user_interaction.api.webhook._get_redis", return_value=mock_r):
        yield mock_r


@pytest.fixture
def webhook_client():
    """FastAPI client with only the webhook router mounted."""
    from services.gateways.user_interaction.api.webhook import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


OPEN_ID = "ou_synthetic_sender"
CHAT_ID = "oc_synthetic_chat"
MESSAGE_ID = "om_synthetic_message"


def _private_event(
    *,
    open_id=OPEN_ID,
    chat_id=CHAT_ID,
    message_id=MESSAGE_ID,
    sender_type="user",
    chat_type="p2p",
    message_type="text",
    text="  @_user_1  @alice hello  ",
    event_type="im.message.receive_v1",
):
    return {
        "header": {"event_type": event_type},
        "event": {
            "sender": {"sender_type": sender_type, "sender_id": {"open_id": open_id}},
            "message": {
                "message_id": message_id,
                "message_type": message_type,
                "chat_type": chat_type,
                "chat_id": chat_id,
                "content": json.dumps({"text": text}),
            },
        },
    }


@pytest.fixture
def signed_webhook(webhook_client, monkeypatch, mock_redis):
    from services.gateways.user_interaction.adapters.feishu_cards import FeishuToolCardRenderer
    from services.gateways.user_interaction.api import webhook
    from services.gateways.user_interaction.core import card_ports
    from shared.integrations.feishu.client import FeishuClient

    encrypt_key = "synthetic-feishu-webhook-key"
    monkeypatch.setattr(webhook.settings, "feishu_verify_signature", True)
    monkeypatch.setattr(webhook.settings, "feishu_encrypt_key", SecretStr(encrypt_key))
    monkeypatch.setattr(card_ports, "_tool_card_renderer", FeishuToolCardRenderer())

    mock_redis.set.side_effect = [True, None]
    mock_redis.get.return_value = None
    feishu = FeishuClient(app_id="synthetic", app_secret="synthetic")
    for name, result in {
        "get_user_info": {"name": "Synthetic Person"},
        "add_reaction": True,
        "send_message": "om_synthetic_reply",
        "reply_message": "om_synthetic_thread_reply",
    }.items():
        monkeypatch.setattr(feishu, name, AsyncMock(return_value=result))
    agent = Mock(handle_request=AsyncMock())
    logger = Mock()
    metrics = Mock()
    for name in ("MESSAGE_DEDUP", "MESSAGES_RECEIVED", "MESSAGES_REPLIED", "CHAT_LATENCY"):
        monkeypatch.setattr(webhook, name, getattr(metrics, name))
    monkeypatch.setattr(webhook, "get_feishu_client", lambda: feishu)
    monkeypatch.setattr(webhook, "get_chat_agent_client", lambda: agent)
    monkeypatch.setattr(webhook, "logger", logger)

    async def post(payload, *, omit=(), wait_for_background=True):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        timestamp, nonce = str(int(time.time())), "synthetic-nonce"
        signed_content = f"{timestamp}{nonce}{encrypt_key}".encode() + body
        headers = {
            "Content-Type": "application/json",
            "X-Lark-Request-Timestamp": timestamp,
            "X-Lark-Request-Nonce": nonce,
            "X-Lark-Signature": hashlib.sha256(signed_content).hexdigest(),
        }
        for header in omit:
            del headers[header]
        transport = ASGITransport(app=webhook_client.app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.post("/webhook/feishu", content=body, headers=headers)
            if wait_for_background:
                await asyncio.gather(*webhook._background_tasks)
            return response

    return SimpleNamespace(post=post, feishu=feishu, agent=agent, logger=logger, metrics=metrics)


def _assert_no_webhook_effects(hook, cache):
    assert cache.mock_calls == []
    assert hook.metrics.mock_calls == []
    hook.feishu.get_user_info.assert_not_called()
    hook.feishu.add_reaction.assert_not_called()
    hook.feishu.send_message.assert_not_called()
    hook.feishu.reply_message.assert_not_called()
    hook.agent.handle_request.assert_not_called()


@pytest.mark.asyncio
async def test_signed_private_text_dispatches_once_and_sends_one_bounded_card(signed_webhook, mock_redis):
    hook = signed_webhook
    reply = "**Literal** [link](https://example.invalid/) " + "你" * 5000
    hook.agent.handle_request.return_value = {"reply": f" {reply} "}

    first = await hook.post(_private_event())
    duplicate = await hook.post(_private_event())

    assert [first.status_code, duplicate.status_code] == [200, 200]
    assert first.json() == duplicate.json() == {"code": 0}
    assert mock_redis.set.await_count == 2
    for claim in mock_redis.set.await_args_list:
        assert claim.args[0] == f"chat:dedup:{MESSAGE_ID}"
    hook.feishu.get_user_info.assert_not_called()
    hook.feishu.add_reaction.assert_not_called()
    hook.agent.handle_request.assert_awaited_once_with({
        "action": "chat_user_assistant",
        "message": "@alice hello",
        "user_id": OPEN_ID,
        "user_name": "",
        "chat_id": CHAT_ID,
        "chat_type": "p2p",
    })
    hook.feishu.reply_message.assert_not_called()
    hook.feishu.send_message.assert_awaited_once()
    delivery = dict(hook.feishu.send_message.await_args.kwargs)
    card = json.loads(delivery.pop("content"))
    assert delivery == {"receive_id": OPEN_ID, "receive_id_type": "open_id", "msg_type": "interactive"}
    assert card["config"]["enable_forward"] is False
    (element,) = card["elements"]
    assert element["tag"] == "div"
    assert element["text"]["tag"] == "plain_text"
    rendered = element["text"]["content"]
    assert rendered.startswith("**Literal** [link](https://example.invalid/) 你")
    assert len(rendered.encode()) <= 4096
    assert MESSAGE_ID not in str(hook.logger.mock_calls)


@pytest.fixture
def single_webhook_turn(monkeypatch):
    from services.gateways.user_interaction.api import webhook

    monkeypatch.setattr(webhook, "_webhook_turns", asyncio.BoundedSemaphore(1))


@pytest.mark.asyncio
async def test_signed_webhook_rejects_at_capacity_before_claim(signed_webhook, mock_redis, single_webhook_turn):
    hook = signed_webhook
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_chat(_request):
        started.set()
        await release.wait()
        return {"reply": "hello"}

    hook.agent.handle_request.side_effect = blocked_chat
    mock_redis.set.side_effect = [True, True]
    retry_event = _private_event(message_id="om_synthetic_other")
    first = asyncio.create_task(hook.post(_private_event()))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        rejected = await asyncio.wait_for(hook.post(retry_event, wait_for_background=False), timeout=5)
        assert rejected.status_code == 503
        mock_redis.set.assert_awaited_once()
    finally:
        release.set()
        accepted = await first

    assert accepted.status_code == 200
    assert (await hook.post(retry_event)).status_code == 200
    assert hook.agent.handle_request.await_count == 2
    assert hook.feishu.send_message.await_count == 2


@pytest.mark.asyncio
async def test_signed_webhook_can_retry_after_redis_failure(signed_webhook, mock_redis, single_webhook_turn):
    hook = signed_webhook
    sentinel = "synthetic Redis error detail"
    mock_redis.set.side_effect = [RedisConnectionError(sentinel), True, None]
    hook.agent.handle_request.return_value = {"reply": "hello"}
    event = _private_event()

    assert (await hook.post(event)).status_code == 503
    hook.agent.handle_request.assert_not_called()
    hook.feishu.send_message.assert_not_called()
    assert sentinel not in str(hook.logger.mock_calls)

    assert (await hook.post(event)).status_code == 200
    assert (await hook.post(event)).status_code == 200
    hook.agent.handle_request.assert_awaited_once()
    hook.feishu.send_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("committed", "retry_deliveries"), [(True, 0), (False, 1)])
async def test_signed_webhook_claim_timeout(
    signed_webhook, mock_redis, single_webhook_turn, monkeypatch, committed, retry_deliveries
):
    from services.gateways.user_interaction.api import webhook

    hook = signed_webhook
    hook.agent.handle_request.return_value = {"reply": "hello"}
    claimed = set()

    async def claim(key, *_args, **_kwargs):
        if mock_redis.set.await_count == 1:
            if committed:
                claimed.add(key)
            await asyncio.Event().wait()
        if key in claimed:
            return None
        claimed.add(key)
        return True

    mock_redis.set.side_effect = claim
    event = _private_event()
    with monkeypatch.context() as deadline:
        deadline.setattr(webhook, "_CLAIM_TIMEOUT_SECONDS", 0)
        assert (await asyncio.wait_for(hook.post(event), timeout=5)).status_code == 503

    assert mock_redis.mock_calls == [call.set(f"chat:dedup:{MESSAGE_ID}", "1", nx=True, ex=300)]
    hook.metrics.MESSAGE_DEDUP.inc.assert_not_called()
    hook.agent.handle_request.assert_not_called()
    hook.feishu.send_message.assert_not_called()
    hook.feishu.reply_message.assert_not_called()

    for _ in range(2):
        assert (await hook.post(event)).status_code == 200
        assert hook.agent.handle_request.await_count == retry_deliveries
        assert hook.feishu.send_message.await_count == retry_deliveries

    assert (await hook.post(_private_event(message_id="om_synthetic_other"))).status_code == 200
    assert hook.agent.handle_request.await_count == retry_deliveries + 1
    assert hook.feishu.send_message.await_count == retry_deliveries + 1


@pytest.mark.asyncio
async def test_signed_webhook_timeout_keeps_claim_and_releases_capacity(
    signed_webhook, mock_redis, single_webhook_turn, monkeypatch
):
    from services.gateways.user_interaction.api import webhook

    hook = signed_webhook
    monkeypatch.setattr(webhook, "_TURN_TIMEOUT_SECONDS", 0)

    async def blocked_chat(_request):
        await asyncio.Event().wait()

    hook.agent.handle_request.side_effect = blocked_chat
    event = _private_event()

    assert (await asyncio.wait_for(hook.post(event), timeout=5)).status_code == 200
    assert (await hook.post(event)).status_code == 200
    assert mock_redis.mock_calls == [call.set(f"chat:dedup:{MESSAGE_ID}", "1", nx=True, ex=300)] * 2
    hook.agent.handle_request.assert_awaited_once()
    hook.feishu.send_message.assert_not_called()
    hook.logger.error.assert_called_once_with("msg_process_timeout", user_hash=webhook._hash_user_id(OPEN_ID))


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", [None, ""])
async def test_signed_webhook_does_not_record_success_without_receipt(signed_webhook, receipt):
    hook = signed_webhook
    hook.agent.handle_request.return_value = {"reply": "hello"}
    hook.feishu.send_message.return_value = receipt

    assert (await hook.post(_private_event())).status_code == 200
    hook.feishu.send_message.assert_awaited_once()
    hook.metrics.MESSAGES_REPLIED.labels.assert_called_once_with(status="error")
    hook.metrics.CHAT_LATENCY.observe.assert_not_called()
    assert "msg_replied" not in [entry.args[0] for entry in hook.logger.info.call_args_list]


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["open_id", "chat_id", "message_id"])
@pytest.mark.parametrize("value", [None, "", 42, " padded ", "UnKnOwN", "ANONYMOUS"])
async def test_signed_event_ignores_invalid_ids(signed_webhook, mock_redis, identifier, value):
    response = await signed_webhook.post(_private_event(**{identifier: value}))

    _assert_no_webhook_effects(signed_webhook, mock_redis)
    assert response.status_code == 200
    assert response.json() == {"code": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"sender_type": None},
        {"sender_type": "app"},
        {"chat_type": "group"},
        {"message_type": "image"},
        {"event_type": "card.action.trigger"},
        {"text": "   "},
        {"text": 42},
        {"text": "@_user_1"},
        {"text": "/需求"},
        {"text": "/unregistered"},
        {"text": "@_user_1 /confirm req_synthetic"},
        {"text": "查看待确认需求"},
        {"text": "待确认清单"},
        {"text": "@_user_1\t确认 REQ_SYNTHETIC"},
        {"text": "拒绝 req_synthetic"},
        {"text": "有什么技能"},
    ],
)
async def test_signed_event_ignores_ineligible_traffic(signed_webhook, mock_redis, overrides):
    response = await signed_webhook.post(_private_event(**overrides))

    _assert_no_webhook_effects(signed_webhook, mock_redis)
    assert response.status_code == 200
    assert response.json() == {"code": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "omitted_header",
    ["X-Lark-Request-Timestamp", "X-Lark-Request-Nonce", "X-Lark-Signature"],
)
async def test_feishu_message_requires_all_signature_headers(signed_webhook, mock_redis, omitted_header):
    response = await signed_webhook.post(_private_event(), omit=(omitted_header,))

    assert response.status_code == 403
    _assert_no_webhook_effects(signed_webhook, mock_redis)


@pytest.mark.asyncio
async def test_feishu_message_verification_disabled_has_no_effects(signed_webhook, mock_redis, monkeypatch):
    from services.gateways.user_interaction.api import webhook

    monkeypatch.setattr(webhook.settings, "feishu_verify_signature", False)
    response = await signed_webhook.post(_private_event(), omit=("X-Lark-Signature",))

    _assert_no_webhook_effects(signed_webhook, mock_redis)
    assert response.status_code in (200, 403)


@pytest.mark.asyncio
async def test_feishu_real_signed_challenge_echoes_token_without_effects(signed_webhook, mock_redis):
    payload = {"challenge": "synthetic-challenge"}
    response = await signed_webhook.post(payload)

    assert response.status_code == 200
    assert response.json() == payload
    _assert_no_webhook_effects(signed_webhook, mock_redis)


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [[], None, b"\xff", {"challenge": 42}])
async def test_signed_feishu_malformed_body_returns_bad_request(signed_webhook, mock_redis, payload):
    response = await signed_webhook.post(payload)

    assert response.status_code == 400
    _assert_no_webhook_effects(signed_webhook, mock_redis)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [{}, {"reply": ""}, {"reply": " \t"}, {"reply": {"content": "wrong type"}}, []])
async def test_signed_private_text_invalid_reply_has_no_delivery(signed_webhook, reply):
    hook = signed_webhook
    hook.agent.handle_request.return_value = reply

    response = await hook.post(_private_event())

    assert response.status_code == 200
    hook.agent.handle_request.assert_awaited_once()
    hook.feishu.send_message.assert_not_called()
    hook.feishu.reply_message.assert_not_called()
    assert not any(
        call.args[0] in {"msg_card_sent", "msg_replied"} for call in hook.logger.info.call_args_list
    )
    assert not any(
        call.kwargs.get("status") == "success" for call in hook.metrics.MESSAGES_REPLIED.labels.call_args_list
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("port", ["chat", "delivery"])
async def test_signed_private_text_errors_do_not_log_provider_data(signed_webhook, port):
    hook = signed_webhook
    sentinel = "upstream response body sentinel"
    error = RuntimeError(f"{sentinel} {OPEN_ID} {CHAT_ID} {MESSAGE_ID}")
    if port == "chat":
        hook.agent.handle_request.side_effect = error
    else:
        hook.agent.handle_request.return_value = {"reply": "hello"}
        hook.feishu.send_message.side_effect = error

    response = await hook.post(_private_event())

    assert response.status_code == 200
    hook.agent.handle_request.assert_awaited_once()
    assert hook.logger.error.called or hook.logger.warning.called
    logs = str(hook.logger.mock_calls)
    for value in (sentinel, OPEN_ID, CHAT_ID, MESSAGE_ID, "@alice hello", "Synthetic Person"):
        assert value not in logs


@pytest.mark.asyncio
async def test_is_duplicate_first_time(mock_redis):
    """First time receiving a message - not a duplicate (Redis SET nx returns True)."""
    from services.gateways.user_interaction.api.webhook import _is_duplicate

    mock_redis.set = AsyncMock(return_value=True)  # nx=True succeeds -> key was set
    result = await _is_duplicate("msg_001")
    assert result is False
    mock_redis.set.assert_awaited_once_with("chat:dedup:msg_001", "1", nx=True, ex=300)


@pytest.mark.asyncio
async def test_is_duplicate_second_time(mock_redis):
    """Same message seen again - duplicate (Redis SET nx returns None/False)."""
    from services.gateways.user_interaction.api.webhook import _is_duplicate

    mock_redis.set = AsyncMock(return_value=None)  # nx=True fails -> key already existed
    result = await _is_duplicate("msg_002")
    assert result is True


def test_challenge_response():
    """ChallengeResponse correctly echoes back the challenge value."""
    from services.gateways.user_interaction.api.schemas import ChallengeResponse

    resp = ChallengeResponse(challenge="test_token_abc")
    assert resp.challenge == "test_token_abc"
    assert resp.model_dump() == {"challenge": "test_token_abc"}


def test_feishu_webhook_signed_challenge_returns_challenge(
    webhook_client, monkeypatch
):
    """The Feishu endpoint verifies signatures before accepting challenge traffic."""
    import services.gateways.user_interaction.api.webhook as webhook_mod

    feishu_client = MagicMock()
    feishu_client.verify_signature.return_value = True
    monkeypatch.setattr(webhook_mod.settings, "feishu_verify_signature", True)
    monkeypatch.setattr(webhook_mod, "get_feishu_client", lambda: feishu_client)

    payload = {"challenge": "test_token_abc"}
    response = webhook_client.post(
        "/webhook/feishu",
        json=payload,
        headers={
            "X-Lark-Request-Timestamp": "1706169600",
            "X-Lark-Request-Nonce": "nonce_abc",
            "X-Lark-Signature": "valid_signature",
        },
    )

    assert response.status_code == 200
    assert response.json() == {"challenge": "test_token_abc"}
    timestamp, nonce, raw_body, signature = feishu_client.verify_signature.call_args.args
    assert timestamp == "1706169600"
    assert nonce == "nonce_abc"
    assert json.loads(raw_body) == payload
    assert signature == "valid_signature"


def test_feishu_webhook_invalid_signature_rejects_challenge(
    webhook_client, monkeypatch
):
    """Invalid signatures fail closed and do not complete URL verification."""
    import services.gateways.user_interaction.api.webhook as webhook_mod

    feishu_client = MagicMock()
    feishu_client.verify_signature.return_value = False
    monkeypatch.setattr(webhook_mod.settings, "feishu_verify_signature", True)
    monkeypatch.setattr(webhook_mod, "get_feishu_client", lambda: feishu_client)

    response = webhook_client.post(
        "/webhook/feishu",
        json={"challenge": "must_not_echo"},
        headers={
            "X-Lark-Request-Timestamp": "1706169600",
            "X-Lark-Request-Nonce": "nonce_abc",
            "X-Lark-Signature": "invalid_signature",
        },
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "Invalid signature"}


def test_feishu_webhook_rejects_bad_signature_before_json_parse(
    webhook_client, monkeypatch
):
    """Signature verification must run before parsing untrusted JSON bodies."""
    import services.gateways.user_interaction.api.webhook as webhook_mod

    feishu_client = MagicMock()
    feishu_client.verify_signature.return_value = False
    monkeypatch.setattr(webhook_mod.settings, "feishu_verify_signature", True)
    monkeypatch.setattr(webhook_mod, "get_feishu_client", lambda: feishu_client)

    response = webhook_client.post(
        "/webhook/feishu",
        content=b"not-json",
        headers={
            "X-Lark-Request-Timestamp": "1706169600",
            "X-Lark-Request-Nonce": "nonce_abc",
            "X-Lark-Signature": "invalid_signature",
            "Content-Type": "application/json",
        },
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "Invalid signature"}
    assert feishu_client.verify_signature.called


def test_feishu_webhook_invalid_json_returns_bad_request_when_signature_disabled(
    webhook_client, monkeypatch
):
    """Development-only unsigned mode still rejects malformed webhook bodies."""
    import services.gateways.user_interaction.api.webhook as webhook_mod

    monkeypatch.setattr(webhook_mod.settings, "feishu_verify_signature", False)

    response = webhook_client.post(
        "/webhook/feishu",
        content=b"not-json",
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid JSON"}


def test_build_reply_card_uses_configured_renderer():
    """Webhook replies use the injected card-renderer port."""
    from services.gateways.user_interaction.api.webhook import _build_reply_card
    from services.gateways.user_interaction.core.card_ports import (
        configure_tool_card_renderer,
    )

    configure_tool_card_renderer(FakeReplyCardRenderer())
    try:
        assert _build_reply_card("Done", 1.2) == {
            "kind": "reply",
            "reply": "Done",
            "elapsed": 1.2,
        }
    finally:
        configure_tool_card_renderer(None)


@pytest.mark.asyncio
async def test_process_message_logs_user_hash_for_direct_card(monkeypatch):
    """Message processing logs hashed user identifiers, not raw platform IDs."""
    import services.gateways.user_interaction.api.webhook as webhook_mod
    from services.gateways.user_interaction.core import card_ports

    feishu_client = MagicMock()
    feishu_client.add_reaction = AsyncMock()
    feishu_client.send_message = AsyncMock(return_value="sent")
    agent = MagicMock()
    agent.handle_request = AsyncMock(return_value={"reply": "Done"})
    logger = MagicMock()

    monkeypatch.setattr(webhook_mod, "get_feishu_client", lambda: feishu_client)
    monkeypatch.setattr(webhook_mod, "get_chat_agent_client", lambda: agent)
    monkeypatch.setattr(webhook_mod, "logger", logger)
    monkeypatch.setattr(webhook_mod, "_metrics_available", False)
    monkeypatch.setattr(card_ports, "_tool_card_renderer", FakeReplyCardRenderer())

    await webhook_mod._process_message(
        "ou_raw_user",
        "hello",
        {"message_id": "msg_1"},
        "p2p",
    )

    card_call = next(call for call in logger.info.call_args_list if call.args[0] == "msg_replied")
    assert card_call.kwargs["user_hash"] == webhook_mod._hash_user_id("ou_raw_user")
    assert "user_id" not in card_call.kwargs


@pytest.mark.asyncio
async def test_process_message_error_logs_user_hash(monkeypatch):
    """Error logs must not include raw platform user IDs."""
    import services.gateways.user_interaction.api.webhook as webhook_mod

    feishu_client = MagicMock()
    feishu_client.add_reaction = AsyncMock()
    feishu_client.send_message = AsyncMock()
    agent = MagicMock()
    sentinel = "upstream response body for ou_raw_user"
    agent.handle_request = AsyncMock(side_effect=RuntimeError(sentinel))
    logger = MagicMock()

    monkeypatch.setattr(webhook_mod, "get_feishu_client", lambda: feishu_client)
    monkeypatch.setattr(webhook_mod, "get_chat_agent_client", lambda: agent)
    monkeypatch.setattr(webhook_mod, "logger", logger)
    monkeypatch.setattr(webhook_mod, "_metrics_available", False)

    await webhook_mod._process_message(
        "ou_raw_user",
        "hello",
        {"message_id": "msg_1"},
        "p2p",
    )

    error_call = next(call for call in logger.error.call_args_list if call.args[0] == "msg_process_error")
    assert error_call.kwargs["user_hash"] == webhook_mod._hash_user_id("ou_raw_user")
    assert "user_id" not in error_call.kwargs
    assert sentinel not in str(logger.mock_calls)
