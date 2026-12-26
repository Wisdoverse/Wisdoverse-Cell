"""Exercise Feishu HTTP adapters against loopback servers."""

import asyncio
import json
import socket
from contextlib import ExitStack
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from shared.core.integration_ports import BitableCreateRejected
from shared.integrations.feishu import bitable, webhook
from shared.integrations.feishu.client import FeishuClient
from shared.integrations.feishu.errors import FeishuAPIError

TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
CARD_PATH = "/open-apis/im/v1/messages"
RECORD_PATH = "/open-apis/bitable/v1/apps/synthetic-app/tables/synthetic-table/records"
TOKEN = "synthetic-token"
MESSAGE_ID = "om_synthetic_ack"
TEXT_MESSAGE_ID = "om_SyntheticAck"
TEXT_MESSAGE_RECEIPT = {"code": 0, "data": {"message_id": TEXT_MESSAGE_ID}}
RECORD_ID = "recSynthetic"
BAD_HTTP_STATUSES = (302, 307, 400, 502)
RESPONSE_CASES = [
    pytest.param(200, 0, True, id="ok"),
    pytest.param(201, 0, True, id="created"),
    *(pytest.param(status, 0, False, id=f"http-{status}") for status in BAD_HTTP_STATUSES),
    pytest.param(200, 10003, False, id="platform-rejection"),
    pytest.param(200, False, False, id="boolean-platform-code"),
]


@pytest.fixture
def serve_http(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with ExitStack() as stack:

        def serve(respond):
            calls = []

            class Handler(BaseHTTPRequestHandler):
                def do_POST(self):
                    self.rfile.read(int(self.headers.get("Content-Length", 0)))
                    path = urlsplit(self.path).path
                    calls.append((self.command, path, self.headers.get("Authorization")))
                    response = respond(path)
                    if response is None:
                        return
                    status, body = response
                    payload = json.dumps(body).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    if status in (302, 307):
                        self.send_header("Location", "/unexpected-redirect")
                    self.end_headers()
                    self.wfile.write(payload)

                do_GET = do_POST

                def log_message(self, *_):
                    pass

            server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
            server.daemon_threads = False
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            thread.start()
            stack.callback(thread.join)
            stack.callback(server.shutdown)
            return f"http://127.0.0.1:{server.server_port}", calls

        yield serve


def new_client(origin):
    return FeishuClient(f"synthetic-app-{uuid4().hex}", "synthetic-secret", f"{origin}/open-apis")


def sdk_responses():
    return {
        TOKEN_PATH: (200, {"code": 0, "tenant_access_token": TOKEN, "expire": 7200}),
        CARD_PATH: (200, {"code": 0, "data": {"message_id": MESSAGE_ID}}),
        RECORD_PATH: (200, {"code": 0, "data": {"record": {"record_id": RECORD_ID}}}),
    }


@pytest.fixture
def sdk_http(serve_http):
    responses = sdk_responses()
    origin, calls = serve_http(responses.get)
    return new_client(origin), responses, calls


def assert_calls(calls, *paths, token=TOKEN):
    assert calls == [
        ("POST", path, None if path == TOKEN_PATH else f"Bearer {token}") for path in paths
    ]


async def send_card(client):
    return await client.send_card("ou_synthetic_fixture", "open_id", {"elements": []})


@pytest.mark.parametrize("status, code, accepted", RESPONSE_CASES)
async def test_explicit_token_requires_http_and_platform_success(sdk_http, status, code, accepted):
    client, responses, calls = sdk_http
    responses[TOKEN_PATH] = (status, {**responses[TOKEN_PATH][1], "code": code})
    if accepted:
        assert await client.get_access_token() == TOKEN
    else:
        with pytest.raises(FeishuAPIError):
            await client.get_access_token()
    assert_calls(calls, TOKEN_PATH)


@pytest.mark.parametrize("status, code, accepted", RESPONSE_CASES)
async def test_card_token_acquisition_requires_http_and_platform_success(
    sdk_http, status, code, accepted
):
    client, responses, calls = sdk_http
    responses[TOKEN_PATH] = (status, {**responses[TOKEN_PATH][1], "code": code})
    if accepted:
        assert await send_card(client) == MESSAGE_ID
        assert_calls(calls, TOKEN_PATH, CARD_PATH)
    else:
        with pytest.raises(FeishuAPIError):
            await send_card(client)
        assert_calls(calls, TOKEN_PATH)


async def test_card_requests_share_first_token_but_keep_request_options(sdk_http, monkeypatch):
    import shared.integrations.feishu.client as client_module

    client, responses, calls = sdk_http
    now = [0]
    monkeypatch.setattr(client_module, "monotonic_ns", lambda: now[0])
    responses[TOKEN_PATH] = (200, {"code": 0, "tenant_access_token": TOKEN, "expire": 1200})
    options = []
    request_option = client._request_option

    async def record_option():
        option = await request_option()
        options.append(option)
        return option

    monkeypatch.setattr(client, "_request_option", record_option)
    results = await asyncio.gather(
        send_card(client),
        client.send_card("ou_second_fixture", "open_id", {"elements": [{"tag": "div"}]}),
    )
    assert results == [MESSAGE_ID, MESSAGE_ID]
    assert_calls(calls, TOKEN_PATH, CARD_PATH, CARD_PATH)
    assert len(options) == 2 and options[0] is not options[1]

    calls.clear()
    responses[TOKEN_PATH] = (200, {"code": 0, "tenant_access_token": "fresh-token", "expire": 1200})
    assert await client.get_access_token() == "fresh-token"
    # Explicit validation preserves the cached send token.
    assert await send_card(client) == MESSAGE_ID
    assert_calls(calls, TOKEN_PATH, CARD_PATH)

    calls.clear()
    responses[TOKEN_PATH] = (200, {"code": 0, "tenant_access_token": TOKEN, "expire": 1200})
    now[0] = 599 * 1_000_000_000
    assert await send_card(client) == MESSAGE_ID
    assert_calls(calls, CARD_PATH)
    now[0] = 600 * 1_000_000_000
    assert await send_card(client) == MESSAGE_ID
    assert_calls(calls, CARD_PATH, TOKEN_PATH, CARD_PATH)


async def test_card_clients_do_not_share_tokens_across_domains(sdk_http, serve_http):
    client, responses, calls = sdk_http
    other_token = "other-token"
    other_responses = responses | {
        TOKEN_PATH: (200, {**responses[TOKEN_PATH][1], "tenant_access_token": other_token})
    }
    origin, other_calls = serve_http(other_responses.get)
    other = FeishuClient(client.app_id, client.app_secret, f"{origin}/open-apis")

    assert await send_card(client) == MESSAGE_ID
    assert await send_card(other) == MESSAGE_ID
    assert_calls(calls, TOKEN_PATH, CARD_PATH)
    assert_calls(other_calls, TOKEN_PATH, CARD_PATH, token=other_token)


async def test_cancelled_token_refresh_releases_waiting_card(serve_http):
    import shared.integrations.feishu.client as client_module

    await client_module._prepare_sdk()
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = Event()
    responses = sdk_responses()
    first_token_request = True

    def respond(path):
        nonlocal first_token_request
        if path == TOKEN_PATH and first_token_request:
            first_token_request = False
            loop.call_soon_threadsafe(started.set)
            # The loop must cancel the first request before the server releases it.
            release.wait(5)
            return None
        return responses.get(path)

    origin, calls = serve_http(respond)
    client = new_client(origin)
    try:
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(send_card(client))
            await started.wait()
            second = tasks.create_task(send_card(client))
            await asyncio.sleep(0)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert await second == MESSAGE_ID
    finally:
        release.set()
    assert_calls(calls, TOKEN_PATH, TOKEN_PATH, CARD_PATH)


@pytest.mark.parametrize("lifetime", [True, 0])
async def test_card_rejects_invalid_token_lifetime(sdk_http, monkeypatch, lifetime):
    import shared.integrations.feishu.client as client_module

    client, responses, calls = sdk_http
    monkeypatch.setattr(client_module, "monotonic_ns", lambda: 10_000_000_000)
    responses[TOKEN_PATH] = (200, {"code": 0, "tenant_access_token": TOKEN, "expire": lifetime})
    with pytest.raises(FeishuAPIError, match="invalid tenant token lifetime"):
        await send_card(client)
    assert_calls(calls, TOKEN_PATH)


async def test_card_rejects_token_that_expires_during_fetch(sdk_http, monkeypatch):
    import shared.integrations.feishu.client as client_module

    client, responses, calls = sdk_http
    times = iter((10_000_000_000, 11_000_000_000))
    monkeypatch.setattr(client_module, "monotonic_ns", lambda: next(times))
    responses[TOKEN_PATH] = (200, {"code": 0, "tenant_access_token": TOKEN, "expire": 1})
    with pytest.raises(FeishuAPIError, match="tenant token expired"):
        await send_card(client)
    assert_calls(calls, TOKEN_PATH)


@pytest.mark.parametrize("status, code, accepted", RESPONSE_CASES)
async def test_card_delivery_requires_http_and_platform_success(sdk_http, status, code, accepted):
    client, responses, calls = sdk_http
    responses[CARD_PATH] = (status, {**responses[CARD_PATH][1], "code": code})
    if accepted:
        assert await send_card(client) == MESSAGE_ID
    else:
        with pytest.raises(FeishuAPIError):
            await send_card(client)
    assert_calls(calls, TOKEN_PATH, CARD_PATH)


@pytest.mark.parametrize(
    "send, path, args",
    [
        pytest.param(
            FeishuClient.send_message,
            CARD_PATH,
            ("ou_synthetic_fixture", "open_id", "text", '{"text": "Synthetic message"}'),
            id="send",
        ),
        pytest.param(
            FeishuClient.reply_message,
            f"{CARD_PATH}/{MESSAGE_ID}/reply",
            (MESSAGE_ID, "Synthetic reply"),
            id="reply",
        ),
    ],
)
@pytest.mark.parametrize(
    "status, body, accepted",
    [
        pytest.param(201, TEXT_MESSAGE_RECEIPT, True, id="created"),
        pytest.param(400, TEXT_MESSAGE_RECEIPT, False, id="http-error"),
        pytest.param(200, {"code": 0, "data": {"message_id": 42}}, False, id="nonstring-id"),
        pytest.param(200, {"code": 0, "data": {"message_id": " \t"}}, False, id="blank-id"),
        pytest.param(200, {"code": 0, "data": {}}, False, id="missing-id"),
        pytest.param(200, {"code": 0}, False, id="missing-data"),
        pytest.param(200, {"data": TEXT_MESSAGE_RECEIPT["data"]}, False, id="missing-code"),
        pytest.param(200, TEXT_MESSAGE_RECEIPT | {"code": "0"}, False, id="string-code"),
        pytest.param(200, TEXT_MESSAGE_RECEIPT | {"code": 0.0}, False, id="float-code"),
        pytest.param(200, TEXT_MESSAGE_RECEIPT | {"code": False}, False, id="boolean-code"),
        pytest.param(200, TEXT_MESSAGE_RECEIPT | {"code": 10003}, False, id="platform-rejection"),
    ],
)
async def test_text_message_requires_valid_delivery_receipt(
    sdk_http, send, path, args, status, body, accepted
):
    client, responses, calls = sdk_http
    responses[path] = (status, body)

    if accepted:
        assert await send(client, *args) == TEXT_MESSAGE_ID
    else:
        with pytest.raises(FeishuAPIError):
            await send(client, *args)
    assert_calls(calls, TOKEN_PATH, path)


@pytest.mark.parametrize(
    "status, code, outcome",
    [
        (200, 0, "receipt"),
        *((status, 0, "uncertain") for status in BAD_HTTP_STATUSES),
        (200, 1254041, "rejected"),
        (400, 1254041, "rejected"),
        (502, 1254041, "uncertain"),
    ],
)
async def test_bitable_create_classifies_the_receipt(sdk_http, monkeypatch, status, code, outcome):
    client, responses, calls = sdk_http
    monkeypatch.setattr(bitable, "get_feishu_client", lambda: client)
    responses[RECORD_PATH] = (status, {**responses[RECORD_PATH][1], "code": code})
    service = bitable.BitableService()

    create = partial(
        service.create_record, {"Name": "Synthetic record"}, "synthetic-app", "synthetic-table"
    )

    if outcome == "receipt":
        assert await create() == RECORD_ID
    elif outcome == "rejected":
        with pytest.raises(BitableCreateRejected):
            await create()
    else:
        with pytest.raises(FeishuAPIError):
            await create()
    assert_calls(calls, TOKEN_PATH, RECORD_PATH)


@pytest.mark.parametrize(
    "status, result, error_type",
    [
        (400, False, "HTTPStatusError"),
        (302, False, "HTTPStatusError"),
        (None, False, "ConnectError"),
        (200, True, None),
    ],
)
async def test_webhook_failure_logs_only_safe_error_type(
    serve_http, monkeypatch, status, result, error_type
):
    path = "/private/webhook/fixture"
    origin, calls = serve_http({path: (status, {"msg": "synthetic response body marker"})}.get)
    log_calls = []
    monkeypatch.setattr(
        webhook.logger, "error", lambda *args, **kwargs: log_calls.append((args, kwargs))
    )

    with socket.socket() as refused_socket:
        if status is None:
            refused_socket.bind(("127.0.0.1", 0))
            origin = f"http://127.0.0.1:{refused_socket.getsockname()[1]}"
        delivered = await webhook.FeishuWebhookClient().send_interactive_card(
            webhook_url=f"{origin}{path}?token=synthetic-query-token", card={"fixture": True}
        )

    assert delivered is result
    assert calls == ([] if status is None else [("POST", path, None)])
    assert log_calls == (
        [] if error_type is None else [(("feishu_webhook_failed",), {"error_type": error_type})]
    )
