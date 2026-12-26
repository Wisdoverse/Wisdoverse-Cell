"""Exercise the Feishu SDK with synthetic HTTP responses."""

from functools import partial
from time import time

import httpx
import pytest
import requests

from shared.core.integration_ports import BitableCreateRejected
from shared.integrations.feishu import bitable
from shared.integrations.feishu.client import FeishuClient
from shared.integrations.feishu.errors import FeishuAPIError

BASE_URL = "https://feishu.test"
TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
CARD_PATH = "/open-apis/im/v1/messages"
RECORD_PATH = "/open-apis/bitable/v1/apps/synthetic-app/tables/synthetic-table/records"
TOKEN = "synthetic-token"
MESSAGE_ID = "om_synthetic_ack"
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
def sdk_http(monkeypatch):
    from lark_oapi.core.cache import LocalCache
    from lark_oapi.core.token.manager import TokenManager

    monkeypatch.setattr(TokenManager, "cache", LocalCache())
    client = FeishuClient("synthetic-app-id", "synthetic-secret", f"{BASE_URL}/open-apis")
    responses = {
        TOKEN_PATH: (200, {"code": 0, "tenant_access_token": TOKEN, "expire": 7200}),
        CARD_PATH: (200, {"code": 0, "data": {"message_id": MESSAGE_ID}}),
        RECORD_PATH: (200, {"code": 0, "data": {"record": {"record_id": RECORD_ID}}}),
    }
    paths = []

    def respond(request):
        path = request.url.path
        paths.append(path)
        if request.url.host != "feishu.test" or path not in responses:
            pytest.fail("Unexpected Feishu HTTP destination")
        if request.method != "POST":
            pytest.fail("Unexpected Feishu HTTP method")
        if path != TOKEN_PATH and request.headers.get("Authorization") != f"Bearer {TOKEN}":
            pytest.fail("Signed Feishu request did not use the synthetic token")
        status, body = responses[path]
        headers = {"Location": "/unexpected-redirect"} if status in (302, 307) else {}
        return httpx.Response(status, json=body, headers=headers)

    def forbid_sync_http(*args, **kwargs):
        pytest.fail("Feishu SDK used synchronous HTTP")

    transport = httpx.MockTransport(respond)

    async def handle_async_request(_transport, request):
        return await transport.handle_async_request(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle_async_request)
    monkeypatch.setattr(httpx.Client, "send", forbid_sync_http)
    monkeypatch.setattr(requests.Session, "request", forbid_sync_http)
    return client, responses, paths


@pytest.fixture
def cached_token(sdk_http):
    from lark_oapi.core.token.manager import TokenManager

    client, _, _ = sdk_http
    # Isolate the signed endpoint's response from the SDK token path.
    TokenManager.cache.set(f"self_tenant_token:{client.app_id}", TOKEN, int(time()) + 3600)


async def send_card(client):
    return await client.send_card("ou_synthetic_fixture", "open_id", {"elements": []})


@pytest.mark.parametrize("status, code, accepted", RESPONSE_CASES)
async def test_explicit_token_requires_http_and_platform_success(sdk_http, status, code, accepted):
    client, responses, paths = sdk_http
    responses[TOKEN_PATH] = (status, {**responses[TOKEN_PATH][1], "code": code})
    if accepted:
        assert await client.get_access_token() == TOKEN
    else:
        with pytest.raises(FeishuAPIError):
            await client.get_access_token()
    assert paths == [TOKEN_PATH]


@pytest.mark.parametrize("status, code, accepted", RESPONSE_CASES)
async def test_card_token_acquisition_requires_http_and_platform_success(
    sdk_http, status, code, accepted
):
    client, responses, paths = sdk_http
    responses[TOKEN_PATH] = (status, {**responses[TOKEN_PATH][1], "code": code})
    if accepted:
        assert await send_card(client) == MESSAGE_ID
        assert paths == [TOKEN_PATH, CARD_PATH]
    else:
        with pytest.raises(FeishuAPIError):
            await send_card(client)
        assert paths == [TOKEN_PATH]


@pytest.mark.usefixtures("cached_token")
@pytest.mark.parametrize("status, code, accepted", RESPONSE_CASES)
async def test_card_delivery_requires_http_and_platform_success(sdk_http, status, code, accepted):
    client, responses, paths = sdk_http
    responses[CARD_PATH] = (status, {**responses[CARD_PATH][1], "code": code})
    if accepted:
        assert await send_card(client) == MESSAGE_ID
    else:
        with pytest.raises(FeishuAPIError):
            await send_card(client)
    assert paths in ([CARD_PATH], [TOKEN_PATH, CARD_PATH])


@pytest.mark.usefixtures("cached_token")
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
    client, responses, paths = sdk_http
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
        with pytest.raises(Exception) as caught:
            await create()
        assert not isinstance(caught.value, BitableCreateRejected)
    assert paths in ([RECORD_PATH], [TOKEN_PATH, RECORD_PATH])
