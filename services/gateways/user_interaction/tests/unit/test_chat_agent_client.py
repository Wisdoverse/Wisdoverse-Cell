"""Tests for the gateway to chat-agent HTTP adapter."""

import json
from datetime import date

import httpx
import pytest
from fastapi import Depends, FastAPI

from services.gateways.user_interaction.adapters import chat_agent_client
from services.gateways.user_interaction.adapters.chat_agent_client import (
    ChatAgentRequestClient,
)
from services.gateways.user_interaction.api import daily_progress
from shared.config import settings
from shared.infra.agent_client import AgentClient
from shared.middleware import APIKeyMiddleware
from shared.middleware.internal_auth import verify_internal_key

CHAT_URL = "https://chat-agent.example:8013"
CHAT_REQUEST_PATH = "/api/v1/chat-agent/requests"
INTERNAL_KEY = "synthetic-internal-key"
API_KEY = "synthetic-api-key"


@pytest.fixture
def chat_http(monkeypatch):
    monkeypatch.setattr(settings, "chat_agent_url", f"{CHAT_URL}/")
    monkeypatch.setattr(settings, "internal_service_key", INTERNAL_KEY)
    monkeypatch.setattr(settings, "pm_api_key", API_KEY)
    monkeypatch.setattr(chat_agent_client, "_chat_agent_client", None)
    requests = []
    responses = {}

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return responses.get(str(request.url), httpx.Response(200, json={"ok": True}))

    async_client = httpx.AsyncClient

    def client(**kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(respond))
        return async_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return requests, responses


@pytest.mark.asyncio
async def test_chat_request_sends_both_keys_and_trace(chat_http) -> None:
    requests, _ = chat_http
    payload = {"action": "chat_user_assistant", "message": "hello", "trace_id": "trace-chat"}

    assert await ChatAgentRequestClient().handle_request(payload) == {"ok": True}

    [request] = requests
    assert request.method == "POST"
    assert str(request.url) == f"{CHAT_URL}{CHAT_REQUEST_PATH}"
    assert request.headers["X-Internal-Key"] == INTERNAL_KEY
    assert request.headers["X-Trace-ID"] == "trace-chat"
    assert json.loads(request.content) == payload
    assert request.headers.get("X-API-Key") == API_KEY


@pytest.mark.asyncio
async def test_protected_daily_progress_proxy_sends_both_keys(chat_http) -> None:
    requests, _ = chat_http
    app = FastAPI()
    app.add_middleware(APIKeyMiddleware)
    app.include_router(daily_progress.router, dependencies=[Depends(verify_internal_key)])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway.example"
    ) as client:
        headers = {"X-API-Key": API_KEY}
        denied = await client.get("/api/daily-progress", headers=headers)
        assert denied.status_code == 401
        assert requests == []

        response = await client.get(
            "/api/daily-progress",
            headers={**headers, "X-Internal-Key": INTERNAL_KEY},
            params={"days": 2, "target_date": "2026-05-17", "user_id": "user-1"},
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    [request] = requests
    assert request.method == "GET"
    assert str(request.url) == (
        f"{CHAT_URL}/api/daily-progress?days=2&target_date=2026-05-17&user_id=user-1"
    )
    assert request.headers["X-Internal-Key"] == INTERNAL_KEY
    assert request.headers.get("X-API-Key") == API_KEY


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "alternate_url",
    [
        "https://other.example:8013",
        "http://chat-agent.example:8013",
        "https://chat-agent.example:8014",
    ],
    ids=["different-host", "different-scheme", "different-port"],
)
async def test_alternate_chat_destination_gets_no_service_keys(chat_http, alternate_url) -> None:
    requests, _ = chat_http

    client = ChatAgentRequestClient(base_url=alternate_url)

    await client.handle_request({"trace_id": "trace-override"})

    [request] = requests
    assert str(request.url) == f"{alternate_url}{CHAT_REQUEST_PATH}"
    assert request.headers["X-Trace-ID"] == "trace-override"
    assert "X-API-Key" not in request.headers
    assert "X-Internal-Key" not in request.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("internal_key", [None, INTERNAL_KEY], ids=["internal-key-unset", "internal-key-set"])
@pytest.mark.parametrize("api_key", [None, API_KEY], ids=["api-key-unset", "api-key-set"])
@pytest.mark.parametrize("trace_id", [None, "trace-routing"], ids=["trace-absent", "trace-present"])
@pytest.mark.parametrize("configured_destination", [True, False], ids=["configured-destination", "alternate-destination"])
async def test_chat_request_routes_keys_only_to_normalized_configured_destination(
    chat_http,
    monkeypatch,
    internal_key,
    api_key,
    trace_id,
    configured_destination,
) -> None:
    requests, _ = chat_http
    monkeypatch.setattr(settings, "internal_service_key", internal_key)
    monkeypatch.setattr(settings, "pm_api_key", api_key)
    destination = f"{CHAT_URL}/" if configured_destination else "https://other.example:8013/"

    await ChatAgentRequestClient(base_url=destination).handle_request(
        {"trace_id": trace_id} if trace_id else {}
    )

    [request] = requests
    assert str(request.url) == f"{destination.rstrip('/')}{CHAT_REQUEST_PATH}"
    assert request.headers.get("X-Trace-ID") == trace_id
    assert request.headers.get("X-Internal-Key") == (internal_key if configured_destination else None)
    assert request.headers.get("X-API-Key") == (api_key if configured_destination else None)


@pytest.mark.asyncio
async def test_generic_agent_client_does_not_send_api_key(chat_http) -> None:
    requests, _ = chat_http

    await AgentClient(CHAT_URL).post(CHAT_REQUEST_PATH, trace_id="trace-generic")

    [request] = requests
    assert str(request.url) == f"{CHAT_URL}{CHAT_REQUEST_PATH}"
    assert request.headers["X-Trace-ID"] == "trace-generic"
    assert request.headers["X-Internal-Key"] == INTERNAL_KEY
    assert "X-API-Key" not in request.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [307, 503], ids=["redirect", "unavailable"])
async def test_chat_request_uses_one_attempt(chat_http, status) -> None:
    requests, responses = chat_http
    url = f"{CHAT_URL}{CHAT_REQUEST_PATH}"
    responses[url] = httpx.Response(
        status, headers={"Location": "https://other.example/redirected"}
    )

    with pytest.raises(httpx.HTTPStatusError) as caught:
        await ChatAgentRequestClient().handle_request({"action": "chat_user_assistant"})

    assert caught.value.response.status_code == status
    assert [str(request.url) for request in requests] == [url]


class FakeAgentClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None, str | None]] = []

    async def post(self, path: str, json: dict | None = None, *, trace_id: str | None = None):
        self.calls.append(("post", path, json or {}, trace_id))
        return {"reply": "ok"}

    async def get(self, path: str, *, trace_id: str | None = None):
        self.calls.append(("get", path, None, trace_id))
        return {"entries": [], "total": 0}


@pytest.mark.asyncio
async def test_chat_agent_request_client_posts_to_internal_request_boundary() -> None:
    fake = FakeAgentClient()
    client = ChatAgentRequestClient(client=fake)

    result = await client.handle_request(
        {"action": "chat_user_assistant", "message": "hello", "trace_id": "tr_1"}
    )

    assert result == {"reply": "ok"}
    assert fake.calls == [
        (
            "post",
            "/api/v1/chat-agent/requests",
            {"action": "chat_user_assistant", "message": "hello", "trace_id": "tr_1"},
            "tr_1",
        )
    ]


@pytest.mark.asyncio
async def test_chat_agent_request_client_gets_daily_progress() -> None:
    fake = FakeAgentClient()
    client = ChatAgentRequestClient(client=fake)

    result = await client.list_daily_progress(
        target_date=date(2026, 5, 17),
        user_id="u_1",
        days=2,
    )

    assert result == {"entries": [], "total": 0}
    assert fake.calls == [
        (
            "get",
            "/api/daily-progress?days=2&target_date=2026-05-17&user_id=u_1",
            None,
            None,
        )
    ]


@pytest.mark.asyncio
async def test_chat_agent_request_client_posts_bitable_operations() -> None:
    fake = FakeAgentClient()
    client = ChatAgentRequestClient(client=fake)

    await client.confirm_bitable_update({"record_id": "rec_1"})
    await client.reject_bitable_operation({"record_id": "rec_1"})
    await client.create_bitable_record({"fields": {"name": "Task"}})

    assert fake.calls == [
        ("post", "/api/bitable/confirm", {"record_id": "rec_1"}, None),
        ("post", "/api/bitable/reject", {"record_id": "rec_1"}, None),
        ("post", "/api/bitable/create", {"fields": {"name": "Task"}}, None),
    ]
