"""Verify budget-bound LiteLLM calls against synthetic HTTP responses."""

import asyncio
import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from threading import Thread

import pytest

from shared.infra.llm_gateway import LLMGateway

pytestmark = pytest.mark.asyncio(loop_scope="module")

OPENAI = "openai/gpt-5-mini"
CLAUDE = "claude-sonnet-4-20250514"
GEMINI = "gemini/gemini-2.5-pro"
OPENROUTER = "openrouter/google/gemini-2.5-pro"
ROUTES = {
    OPENAI: ("/v1", "/v1/chat/completions"),
    CLAUDE: ("", "/v1/messages"),
    GEMINI: ("/v1beta", "/v1beta/models/gemini-2.5-pro:generateContent"),
    OPENROUTER: ("/api/v1", "/api/v1/chat/completions"),
}
REPLY = "Synthetic reply"


@pytest.fixture(autouse=True)
def local_litellm(monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    import_module("litellm")


@contextmanager
def loopback(response, first_status=200):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            requests.append(("GET", self.path.partition("?")[0]))
            self.send_error(405)

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(("POST", self.path.partition("?")[0]))
            status = first_status if len(requests) == 1 else 200
            if status == 307:
                self.send_response(307)
                self.send_header("Location", "/after-redirect")
                self.end_headers()
                return

            body = response if status == 200 else {"error": {"message": "Synthetic overload"}}
            payload = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join()


def reply(model, counts):
    if model == CLAUDE:
        body = {
            "id": "msg_local",
            "model": model,
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": REPLY}],
            "stop_reason": "end_turn",
        }
        usage_key = "usage"
        fields = ("input_tokens", "output_tokens")
    elif model == GEMINI:
        body = {
            "candidates": [{
                "content": {"role": "model", "parts": [{"text": REPLY}]},
                "finishReason": "STOP",
                "index": 0,
            }],
            "modelVersion": model.removeprefix("gemini/"),
        }
        usage_key = "usageMetadata"
        fields = ("promptTokenCount", "candidatesTokenCount")
    else:
        body = {
            "id": "chatcmpl_local",
            "model": model.split("/", 1)[1],
            "object": "chat.completion",
            "created": 1,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": REPLY},
                "finish_reason": "stop",
            }],
        }
        usage_key = "usage"
        fields = ("prompt_tokens", "completion_tokens")
    if counts is not None:
        body[usage_key] = {field: count for field, count in zip(fields, counts) if count is not None}
    return body


async def budget_bound_call(model, base_url):
    gateway = LLMGateway(api_key="synthetic-loopback", base_url=base_url + ROUTES[model][0], timeout=1)
    return await asyncio.wait_for(
        gateway._litellm_messages_create({
            "model": model,
            "messages": [{"role": "user", "content": "Synthetic prompt"}],
            "max_tokens": 64,
            "_budget_bound": True,
        }),
        timeout=15,
    )


@pytest.mark.parametrize(
    ("model", "first_status"),
    [(OPENAI, 503), *((model, 307) for model in ROUTES)],
)
async def test_budget_bound_call_sends_one_post_on_overload_or_redirect(model, first_status):
    with loopback(reply(model, (11, 7)), first_status) as (base_url, requests):
        try:
            with pytest.raises(Exception):
                await budget_bound_call(model, base_url)
        finally:
            assert requests == [("POST", ROUTES[model][1])]


@pytest.mark.parametrize(
    ("model", "counts", "reported"),
    [
        (OPENAI, (11, 7), True),
        (OPENAI, (0, 0), True),
        (OPENAI, None, False),
        (OPENAI, (11, None), False),
        (OPENAI, (True, "7"), False),
        (CLAUDE, (11, 7), True),
        (CLAUDE, (None, 7), False),
        (GEMINI, (0, 0), True),
        (GEMINI, (11, None), False),
        (OPENROUTER, (11, 7), True),
        (OPENROUTER, None, False),
    ],
)
async def test_budget_bound_usage_tracks_complete_wire_counters(model, counts, reported):
    with loopback(reply(model, counts)) as (base_url, requests):
        response = await budget_bound_call(model, base_url)
    assert requests == [("POST", ROUTES[model][1])]
    assert response.content[0].text == REPLY
    if reported:
        assert (response.usage.input_tokens, response.usage.output_tokens) == counts
    assert getattr(response.usage, "reported", None) is reported


@pytest.mark.parametrize(
    ("model", "field", "duplicate"),
    [
        (OPENAI, b'"usage": ', b'"usage": {"prompt_tokens": 991, "completion_tokens": 37}, '),
        (GEMINI, b'"promptTokenCount": ', rb'"promptTokenCoun\u0074": 991, '),
    ],
    ids=["duplicate-usage", "duplicate-escaped-token-count"],
)
async def test_budget_bound_usage_rejects_duplicate_wire_fields(model, field, duplicate):
    body = json.dumps(reply(model, (11, 7))).encode().replace(field, duplicate + field, 1)
    with loopback(body) as (base_url, requests):
        response = await budget_bound_call(model, base_url)
    assert requests == [("POST", ROUTES[model][1])]
    assert response.content[0].text == REPLY
    assert response.usage.reported is False


@pytest.mark.parametrize(
    ("model", "field", "value"),
    [
        pytest.param(OPENAI, "choices", [], id="openai-empty-choices"),
        pytest.param(
            OPENROUTER,
            "choices",
            [{
                "index": 0,
                "message": {"role": "assistant", "content": REPLY},
                "finish_reason": "error",
                "error": {"code": 502, "message": "Synthetic provider error"},
            }],
            id="openrouter-choice-error",
        ),
        pytest.param(
            GEMINI,
            "error",
            {"code": 500, "message": "Synthetic provider error", "status": "INTERNAL"},
            id="gemini-error-with-candidate",
        ),
        pytest.param(GEMINI, "candidates", None, id="gemini-missing-candidates"),
    ],
)
async def test_budget_bound_usage_rejects_failed_response_envelopes(model, field, value):
    response_validation_error = import_module("openai").APIResponseValidationError
    body = reply(model, (11, 7))
    if value is None:
        del body[field]
    else:
        body[field] = value
    with loopback(body) as (base_url, requests):
        try:
            response = await budget_bound_call(model, base_url)
        except response_validation_error as exc:
            assert exc.status_code == 200
        else:
            assert response.usage.reported is False
        finally:
            assert requests == [("POST", ROUTES[model][1])]


async def test_budget_bound_usage_reports_tool_only_reply():
    body = reply(OPENROUTER, (11, 7))
    choice = body["choices"][0]
    choice["finish_reason"] = "tool_calls"
    choice["message"] = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "call_local",
            "type": "function",
            "function": {"name": "inspect_status", "arguments": "{}"},
        }],
    }
    with loopback(body) as (base_url, requests):
        response = await budget_bound_call(OPENROUTER, base_url)
    assert requests == [("POST", ROUTES[OPENROUTER][1])]
    assert [(block.type, block.name) for block in response.content] == [("tool_use", "inspect_status")]
    assert (response.usage.input_tokens, response.usage.output_tokens) == (11, 7)
    assert response.usage.reported is True
