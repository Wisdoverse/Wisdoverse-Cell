"""Constrain each funded LiteLLM call to one qualified HTTP request."""

import json
import math
import os
import re
import sys
from dataclasses import dataclass
from typing import Any

import httpx

# These are the non-streaming endpoint shapes verified for LiteLLM 1.103.2.
_ENDPOINTS = {
    "anthropic": (
        "https://api.anthropic.com",
        "/v1/messages",
        ("ANTHROPIC_API_BASE", "ANTHROPIC_BASE_URL"),
    ),
    "openai": (
        "https://api.openai.com/v1",
        "/chat/completions",
        ("OPENAI_BASE_URL", "OPENAI_API_BASE"),
    ),
    "openrouter": ("https://openrouter.ai/api/v1", "/chat/completions", ("OPENROUTER_API_BASE",)),
    "gemini": (
        "https://generativelanguage.googleapis.com/v1beta",
        "/models/{model}:generateContent",
        ("GEMINI_API_BASE",),
    ),
}
_KEY_NAMES = {
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY", "OR_API_KEY"),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
}
_USAGE_FIELDS = {
    "anthropic": (
        "usage",
        ("input_tokens", "output_tokens"),
        ("cache_read_input_tokens", "cache_creation_input_tokens"),
    ),
    "gemini": (
        "usageMetadata",
        ("promptTokenCount", "candidatesTokenCount"),
        (
            "thoughtsTokenCount",
            "cachedContentTokenCount",
            "toolUsePromptTokenCount",
            "totalTokenCount",
        ),
    ),
}
_CHAT_USAGE_FIELDS = ("usage", ("prompt_tokens", "completion_tokens"), ("total_tokens",))


@dataclass(frozen=True)
class _Route:
    provider: str
    model: str
    api_base: str
    url: httpx.URL


def validate_budget_route(
    model: str, *, api_base: str, api_key: str | None, timeout: float, temperature: float | None
) -> tuple[_Route, str]:
    """Validate local funded request settings and resolve the route and credential."""
    # Importing LiteLLM can fetch its cost map during budget admission.
    litellm = sys.modules.get("litellm")
    if model.startswith("claude-"):
        model = f"anthropic/{model}"
    provider, _, name = model.partition("/")
    qualified = (
        provider == "openai"
        and name in {"gpt-5", "gpt-5-mini", "gpt-4o-mini"}
        or provider == "anthropic"
        and re.fullmatch(
            r"claude-(?:[34][a-z0-9.-]*|(?:haiku|opus|sonnet)-[a-z0-9][a-z0-9.-]*)", name
        )
        or provider == "gemini"
        and re.fullmatch(r"gemini-[a-z0-9][a-z0-9.-]*", name)
        or provider == "openrouter"
        and re.fullmatch(r"(?!openrouter/)[a-z0-9-]+/[a-zA-Z0-9][a-zA-Z0-9.-]*", name)
    )
    if not qualified:
        raise ValueError("The model route does not support funded calls.")
    if provider == "openai" and name in {"gpt-5", "gpt-5-mini"} and temperature not in (None, 1):
        raise ValueError("The funded model route requires a temperature of 1 or omission.")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("The funded request requires a positive finite timeout.")
    api_key = api_key or next(
        (value for key in _KEY_NAMES[provider] if (value := os.getenv(key))), None
    )
    if not isinstance(api_key, str) or not api_key.strip() or api_key.startswith(("os.environ/", "oidc/")):
        raise ValueError("The funded model route requires a provider credential.")
    if (
        model in (getattr(litellm, "model_alias_map", None) or {})
        or getattr(litellm, "model_fallbacks", None) is not None
        or getattr(litellm, "use_litellm_proxy", False)
        or os.getenv("USE_LITELLM_PROXY", "").lower() == "true"
        or getattr(litellm, "callbacks", None)
        or getattr(litellm, "secret_manager_client", None) is not None
    ):
        raise ValueError("LiteLLM routing overrides do not support funded calls.")

    default_base, suffix, env_names = _ENDPOINTS[provider]
    effective_base = api_base or getattr(litellm, "api_base", None)
    if not effective_base:
        effective_base = next(
            (value for key in env_names if (value := os.getenv(key))), default_base
        )
    if not isinstance(effective_base, str) or "?" in effective_base or "#" in effective_base:
        raise ValueError("The API endpoint does not support funded calls.")
    effective_base = effective_base.rstrip("/")
    if provider == "anthropic":
        effective_base = effective_base.removesuffix(suffix)
    try:
        parsed = httpx.URL(effective_base)
    except (ValueError, httpx.InvalidURL):
        raise ValueError("The API endpoint does not support funded calls.") from None
    loopback = (
        parsed.scheme == "http"
        and parsed.host in {"127.0.0.1", "::1"}
        and not parsed.userinfo
        and not parsed.query
        and not parsed.fragment
        and parsed.path == httpx.URL(default_base).path
    )
    if effective_base != default_base and not loopback:
        raise ValueError("The API endpoint does not support funded calls.")

    route = _Route(
        provider, name, effective_base, httpx.URL(effective_base + suffix.format(model=name))
    )
    return route, api_key


def _has_completed_reply(provider: str, body: dict) -> bool:
    if body.get("error") is not None:
        return False
    if provider == "anthropic":
        return (
            body.get("type") == "message"
            and body.get("role") == "assistant"
            and isinstance(body.get("content"), list)
            and body.get("stop_reason") in (
                "end_turn", "max_tokens", "stop_sequence", "tool_use", "refusal",
                "pause_turn", "model_context_window_exceeded",
            )
        )

    choices = body.get("candidates" if provider == "gemini" else "choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return False
    choice = choices[0]
    if choice.get("error") is not None:
        return False
    if provider == "gemini":
        feedback = body.get("promptFeedback", {})
        content = choice.get("content")
        return (
            isinstance(feedback, dict)
            and "blockReason" not in feedback
            and choice.get("finishReason") in ("STOP", "MAX_TOKENS")
            and isinstance(content, dict)
            and isinstance(content.get("parts"), list)
        )

    message = choice.get("message")
    return (
        isinstance(message, dict)
        and message.get("role") == "assistant"
        and choice.get("finish_reason") in (
            "stop", "length", "tool_calls", "function_call", "content_filter",
        )
    )


def _wire_usage(provider: str, body: dict) -> tuple[int, int] | None:
    key, primary, optional = _USAGE_FIELDS.get(provider, _CHAT_USAGE_FIELDS)
    usage = body.get(key)
    if not isinstance(usage, dict):
        return None
    counts: list[int] = []
    for field in primary:
        value = usage.get(field)
        if type(value) is not int or value < 0:
            return None
        counts.append(value)
    for field in optional:
        value = usage.get(field, 0)
        if type(value) is not int or value < 0:
            return None
        counts.append(value)
    input_tokens, output_tokens, *auxiliary = counts
    if provider == "anthropic":
        input_tokens += sum(auxiliary)
    elif provider == "gemini":
        thoughts, cached, tool_input, total = auxiliary
        if cached > input_tokens or tool_input:
            return None
        output_tokens += thoughts
        if "totalTokenCount" in usage and total != input_tokens + output_tokens:
            return None
    elif "total_tokens" in usage and auxiliary[0] != input_tokens + output_tokens:
        return None
    return input_tokens, output_tokens


async def budget_completion(
    acompletion: Any, kwargs: dict, timeout: float
) -> tuple[Any, tuple[int, int] | None]:
    """Run LiteLLM with one request guard and capture the provider counters."""
    route, api_key = validate_budget_route(
        kwargs["model"],
        api_base=kwargs.get("api_base", ""),
        api_key=kwargs.get("api_key"),
        timeout=timeout,
        temperature=kwargs.get("temperature"),
    )

    from litellm import get_llm_provider
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
    from litellm.llms.openai.openai import AsyncOpenAI

    model = f"{route.provider}/{route.model}"
    wire_model, wire_provider, _, wire_base = get_llm_provider(
        model=model, custom_llm_provider=route.provider, api_base=route.api_base
    )
    if (wire_model, wire_provider, wire_base) != (route.model, route.provider, route.api_base):
        raise ValueError("LiteLLM changed the funded model route.")

    sent = False
    success = False
    usage = None

    async def before_request(request: httpx.Request) -> None:
        nonlocal sent
        if sent:
            raise RuntimeError("A second funded model request was blocked.")
        if route.provider == "gemini" and set(request.url.params) <= {"key"}:
            request_url = request.url.copy_with(query=None)
        else:
            request_url = request.url
        if request.method != "POST" or request_url != route.url:
            raise RuntimeError("An unqualified funded model endpoint was blocked.")
        if route.provider != "gemini":
            body = _request_body(request)
            if body.get("model") != route.model or body.get("stream", False) is not False:
                raise RuntimeError("An unqualified funded model request was blocked.")
            if route.provider == "openrouter" and {"models", "route", "provider"} & body.keys():
                raise RuntimeError("An OpenRouter routing override was blocked.")
        sent = True

    class GuardedHTTPClient(httpx.AsyncClient):
        async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
            nonlocal success, usage
            response = await super().send(request, **kwargs)
            if not response.is_success:
                return response
            await response.aread()
            success = True
            duplicate_keys = False

            def decode_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                nonlocal duplicate_keys
                values = dict(pairs)
                duplicate_keys = duplicate_keys or len(values) != len(pairs)
                return values

            try:
                body = response.json(object_pairs_hook=decode_object)
            except ValueError:
                return response
            if not isinstance(body, dict):
                return response
            counts = None if duplicate_keys else _wire_usage(route.provider, body)
            if counts is not None:
                if _has_completed_reply(route.provider, body):
                    usage = counts
                return response
            if route.provider not in _USAGE_FIELDS:
                return response

            # The native parsers require usage fields even when the response contains valid content.
            key, primary, _ = _USAGE_FIELDS[route.provider]
            wire_usage = body.get(key)
            counts = wire_usage if isinstance(wire_usage, dict) else {}
            body[key] = {
                field: value if type(value := counts.get(field)) is int and value >= 0 else 0
                for field in primary
            }
            headers = httpx.Headers(response.headers)
            headers.pop("content-encoding", None)
            headers.pop("content-length", None)
            return httpx.Response(
                response.status_code,
                headers=headers,
                json=body,
                request=response.request,
                extensions=response.extensions,
            )

    def make_client() -> httpx.AsyncClient:
        return GuardedHTTPClient(
            timeout=timeout,
            event_hooks={"request": [before_request]},
            follow_redirects=False,
            trust_env=False,
        )

    class GuardedHTTPHandler(AsyncHTTPHandler):
        def create_client(self, *args: Any, **kwargs: Any) -> httpx.AsyncClient:
            # LiteLLM may replace a connection. Each client uses the same guard.
            return make_client()

    options = {
        key: kwargs[key]
        for key in ("messages", "max_tokens", "temperature", "tools")
        if key in kwargs
    }
    options.update(
        model=model,
        api_base=str(route.url) if route.provider == "anthropic" else route.api_base,
        api_key=api_key,
        custom_llm_provider=route.provider,
        timeout=timeout,
        stream=False,
        num_retries=0,
        max_retries=0,
        caching=False,
        cache={"no-cache": True, "no-store": True},
        _skip_responses_api_bridge=True,
    )
    if route.provider == "openai":
        async with make_client() as http_client:
            client = AsyncOpenAI(
                api_key=api_key,
                base_url=route.api_base,
                max_retries=0,
                timeout=timeout,
                http_client=http_client,
            )
            response = await acompletion(**options, client=client)
    else:
        handler = GuardedHTTPHandler(timeout=timeout)
        try:
            response = await acompletion(**options, client=handler)
        finally:
            await handler.close()
    if not success:
        raise RuntimeError("LiteLLM returned without a successful funded model request.")
    return response, usage


def _request_body(request: httpx.Request) -> dict:
    try:
        body = json.loads(request.content)
    except ValueError:
        raise RuntimeError("An unqualified funded model request was blocked.") from None
    if not isinstance(body, dict):
        raise RuntimeError("An unqualified funded model request was blocked.")
    return body
