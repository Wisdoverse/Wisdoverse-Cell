"""Runtime-level API error envelope contract tests."""

from __future__ import annotations

from datetime import datetime
from importlib import import_module
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import APIRouter, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from prometheus_client.parser import text_string_to_metric_families
from pydantic import BaseModel
from structlog import wrap_logger
from structlog.contextvars import merge_contextvars
from structlog.testing import LogCapture

from shared import middleware
from shared.api import ERROR_CODE_HEADER, TRACE_ID_HEADER, ApiErrorCode, error_headers
from shared.app import create_agent_app
from shared.config import settings
from shared.middleware import error_handler
from shared.observability.privacy import hash_identifier
from shared.schemas.agent import BaseAgent
from shared.schemas.error import ErrorResponse
from shared.schemas.event import Event
from shared.utils.logger import redact_log_event

INTERNAL_ERROR_MESSAGE = "Internal service error. Please try again later."

RUNTIME_APP_MODULES = [
    "agents.qa_agent.app.main",
    "agents.pjm_agent.app.main",
    "agents.dev_agent.app.main",
    "shared.capabilities.analysis.app.main",
    "shared.capabilities.sync.app.main",
    "services.gateways.channel.app.main",
    "services.gateways.user_interaction.app.main",
    "services.orchestration.coordinator.app.main",
]


class _ContractAgent(BaseAgent):
    def __init__(self) -> None:
        super().__init__(
            agent_id="contract-agent",
            agent_name="Contract Agent",
        )

    async def handle_event(self, event: Event) -> list[Event]:
        return []

    async def handle_request(self, request: dict) -> dict:
        return {"ok": True, "request": request}


class _ContractCommand(BaseModel):
    name: str
    count: int


def _assert_error_body(
    body: dict[str, Any],
    *,
    code: str,
    message: str,
    trace_id: str,
    detail: Any,
) -> ErrorResponse:
    envelope = ErrorResponse.model_validate(body)
    assert envelope.code == code
    assert envelope.message == message
    assert envelope.trace_id == trace_id
    assert body["detail"] == detail
    assert body["timestamp"] == envelope.timestamp
    datetime.fromisoformat(body["timestamp"])
    return envelope


def _create_contract_app():
    router = APIRouter(prefix="/contract")

    @router.get("/http-error")
    async def http_error():
        raise HTTPException(
            status_code=409,
            detail="domain_conflict",
            headers=error_headers(code="contract.domain_conflict"),
        )

    @router.post("/validation")
    async def validation_error(command: _ContractCommand):
        return command.model_dump()

    @router.get("/unexpected")
    async def unexpected_error():
        raise RuntimeError("database password leaked")

    return create_agent_app(
        _ContractAgent(),
        title="Contract Agent",
        routers=[router],
        include_api_key_middleware=False,
        evolution_enabled=False,
        harden_excluded=True,
    )


def _load_app(module_name: str) -> Any:
    return import_module(module_name).app


@pytest.mark.asyncio
async def test_create_agent_app_exposes_runtime_prometheus_metrics() -> None:
    app = _create_contract_app()

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.post("/agent/request", json={"action": "describe"})
        metrics_response = await client.get("/metrics")

    assert response.status_code == 200
    assert metrics_response.status_code == 200
    assert metrics_response.headers["content-type"].startswith("text/plain")
    metrics_body = metrics_response.text
    assert "wisdoverse_cell_http_requests_total" in metrics_body
    assert 'method="POST"' in metrics_body
    assert 'path="/agent/request"' in metrics_body
    assert 'status_code="200"' in metrics_body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "route", "status", "code", "label", "unexpected"),
    [
        pytest.param("GET", "records", 200, None, "/records/{record_id}", None, id="matched"),
        pytest.param(
            "GET", "missing", 404, ApiErrorCode.HTTP_ERROR, "unmatched", None, id="missing"
        ),
        pytest.param(
            "GET",
            "records",
            401,
            ApiErrorCode.API_KEY_INVALID_OR_MISSING,
            "unmatched",
            None,
            id="auth-rejected",
        ),
        pytest.param(
            "FIXTUREMETHOD", "missing", 404, ApiErrorCode.HTTP_ERROR, "unmatched", None,
            id="unknown-method",
        ),
        *[
            pytest.param(
                method,
                "failure",
                500,
                ApiErrorCode.INTERNAL_ERROR,
                "/failure/{record_id}",
                (exception_type, message),
                id=(
                    "unhandled"
                    if (method, exception_type, form) == ("GET", RuntimeError, "plain")
                    else f"unhandled-{method}-{exception_type.__name__}-{form}"
                ),
            )
            for method in ("GET", "POST")
            for exception_type in (RuntimeError, ValueError, KeyError)
            for form, message in (
                ("plain", "FixtureErrorMarker"),
                ("multiline", "FixtureErrorMarker\nFixtureErrorSecondLineMarker"),
            )
        ],
    ],
)
async def test_runtime_http_observability(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    route: str,
    status: int,
    code: ApiErrorCode | None,
    label: str,
    unexpected: tuple[type[Exception], str] | None,
) -> None:
    capture = LogCapture()
    logger = wrap_logger(None, processors=[merge_contextvars, redact_log_event, capture])
    monkeypatch.setattr(middleware, "logger", logger)
    monkeypatch.setattr(error_handler, "logger", logger)
    monkeypatch.setattr(middleware.RateLimitMiddleware, "_get_redis", AsyncMock(return_value=None))
    monkeypatch.setattr(settings, "pm_api_key", "FixtureKey")
    app = create_agent_app(_ContractAgent(), evolution_enabled=False, harden_excluded=True)

    @app.get("/records/{record_id}")
    async def record(record_id: str, request: Request):
        logger.info("runtime_context")
        logger.info("runtime_explicit_trace", trace_id=request.state.trace_id)
        return {"request_id": request.state.request_id, "trace_id": request.state.trace_id}

    if unexpected is not None:
        exception_type, exception_message = unexpected

        @app.get("/failure/{record_id}")
        @app.post("/failure/{record_id}")
        async def failure(record_id: str):
            raise exception_type(exception_message)

    ids = {"request_id": "FixtureRequestMarker", "trace_id": "FixtureTraceMarker"}
    headers = {"X-Request-ID": ids["request_id"], TRACE_ID_HEADER: ids["trace_id"]}
    if status != 401:
        headers["X-API-Key"] = "FixtureKey"
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        response = await client.request(
            method,
            f"/{route}/FixturePathMarker",
            params={"q": "FixtureQueryMarker"},
            headers=headers,
        )
        metrics = await client.get("/metrics")

    assert response.status_code == status
    assert response.headers[TRACE_ID_HEADER] == ids["trace_id"]
    if status < 500:
        assert response.headers["X-Request-ID"] == ids["request_id"]
    if code is None:
        assert response.json() == ids
    else:
        assert response.headers[ERROR_CODE_HEADER] == code.value
        assert response.json()["trace_id"] == ids["trace_id"]
        assert response.json()["code"] == code.value
    if unexpected is not None:
        body = response.json()
        envelope = _assert_error_body(
            body,
            code=ApiErrorCode.INTERNAL_ERROR.value,
            message=INTERNAL_ERROR_MESSAGE,
            trace_id=ids["trace_id"],
            detail=INTERNAL_ERROR_MESSAGE,
        )
        assert envelope.details is None
        assert body == {**envelope.model_dump(), "detail": INTERNAL_ERROR_MESSAGE}
    assert metrics.status_code == 200

    events = {entry["event"]: entry for entry in capture.entries}
    expected_method = method if method in ("GET", "POST") else "OTHER"
    labels = {"method": expected_method, "path": label}
    samples = [
        sample
        for family in text_string_to_metric_families(metrics.text)
        for sample in family.samples
    ]
    checks = {
        "metric count": any(
            sample.name == "wisdoverse_cell_http_requests_total"
            and sample.labels == {**labels, "status_code": str(status)}
            and sample.value == 1
            for sample in samples
        ),
        "metric duration": any(
            sample.name == "wisdoverse_cell_http_request_duration_seconds_sum"
            and sample.labels == labels
            and sample.value > 0
            for sample in samples
        ),
    }
    if status != 401 or "access" in events:
        access = events["access"]
        latency = access.get("latency_ms")
        checks["access status"] = access.get("status") == status
        checks["access latency"] = isinstance(latency, (float, int)) and latency >= 0
        checks["access method"] = access.get("method") == expected_method
        checks["access route"] = access.get("path") == label
        for field, value in ids.items():
            if field in access:
                checks[f"access {field} correlation"] = access[field] == hash_identifier(value)
    if status == 200:
        checks["runtime correlation"] = all(
            events[event].get(field) == hash_identifier(value)
            for event in ("runtime_context", "runtime_explicit_trace")
            for field, value in ids.items()
        )
    elif status == 401:
        checks["auth rejection log"] = "api_key_rejected" in events
    elif unexpected is not None:
        checks["class-only exception log"] = [
            entry for entry in capture.entries if entry["event"] == "unhandled_exception"
        ] == [
            {
                "event": "unhandled_exception",
                "log_level": "error",
                "error_type": exception_type.__name__,
                "method": expected_method,
                "path": label,
                "trace_id": hash_identifier(ids["trace_id"]),
            },
        ]

    recorded = repr(capture.entries) + metrics.text
    for description, marker in {
        "path": "FixturePathMarker",
        "query": "FixtureQueryMarker",
        "exception": "FixtureErrorMarker",
        "exception second line": "FixtureErrorSecondLineMarker",
        "request ID": ids["request_id"],
        "trace ID": ids["trace_id"],
        "unknown method": "FIXTUREMETHOD",
    }.items():
        checks[f"absent raw {description}"] = marker not in recorded
    failures = [name for name, passed in checks.items() if not passed]
    if failures:
        pytest.fail(", ".join(failures), pytrace=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("module_name", RUNTIME_APP_MODULES)
async def test_runtime_apps_return_shared_error_envelope_for_auth_failures(
    module_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every shared runtime app should expose the same API error envelope."""
    app = _load_app(module_name)
    trace_id = f"trace-contract-{module_name.rsplit('.', 2)[0].replace('.', '-')}"

    monkeypatch.setattr(settings, "internal_service_key", "contract-secret")
    monkeypatch.setattr(settings, "pm_api_key", "")
    monkeypatch.setattr(settings, "app_env", "test")

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/agent/request",
            headers={TRACE_ID_HEADER: trace_id},
            json={"action": "describe"},
        )

    body = response.json()
    assert response.status_code == 401
    assert response.headers[ERROR_CODE_HEADER] == ApiErrorCode.INTERNAL_AUTH_UNAUTHORIZED.value
    assert response.headers[TRACE_ID_HEADER] == trace_id
    envelope = _assert_error_body(
        body,
        code=ApiErrorCode.INTERNAL_AUTH_UNAUTHORIZED.value,
        message="Unauthorized",
        trace_id=trace_id,
        detail="Unauthorized",
    )
    assert envelope.details is None


@pytest.mark.asyncio
async def test_create_agent_app_http_exception_uses_shared_error_envelope() -> None:
    """HTTPException responses keep legacy detail and add the structured body."""
    app = _create_contract_app()
    trace_id = "trace-contract-http-error"

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.get(
            "/contract/http-error",
            headers={TRACE_ID_HEADER: trace_id},
        )

    assert response.status_code == 409
    assert response.headers[ERROR_CODE_HEADER] == "contract.domain_conflict"
    assert response.headers[TRACE_ID_HEADER] == trace_id
    envelope = _assert_error_body(
        response.json(),
        code="contract.domain_conflict",
        message="domain_conflict",
        trace_id=trace_id,
        detail="domain_conflict",
    )
    assert envelope.details is None


@pytest.mark.asyncio
async def test_create_agent_app_validation_errors_use_shared_error_envelope() -> None:
    """Request-validation failures expose a machine-readable details payload."""
    app = _create_contract_app()
    trace_id = "trace-contract-validation"

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/contract/validation",
            headers={TRACE_ID_HEADER: trace_id},
            json={"name": "missing-count"},
        )

    body = response.json()
    assert response.status_code == 422
    assert response.headers[ERROR_CODE_HEADER] == ApiErrorCode.REQUEST_VALIDATION_FAILED.value
    assert response.headers[TRACE_ID_HEADER] == trace_id
    envelope = _assert_error_body(
        body,
        code=ApiErrorCode.REQUEST_VALIDATION_FAILED.value,
        message="Request validation failed",
        trace_id=trace_id,
        detail=body["detail"],
    )
    assert envelope.details is not None
    assert "errors" in envelope.details
    assert body["details"]["errors"][0]["loc"] == ["body", "count"]
    assert body["detail"][0]["loc"] == ["body", "count"]


@pytest.mark.asyncio
async def test_create_agent_app_unhandled_errors_are_sanitized() -> None:
    """Unhandled server errors must not leak internal exception details."""
    app = _create_contract_app()
    trace_id = "trace-contract-internal"

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        response = await client.get(
            "/contract/unexpected",
            headers={TRACE_ID_HEADER: trace_id},
        )

    body = response.json()
    assert response.status_code == 500
    assert response.headers[ERROR_CODE_HEADER] == ApiErrorCode.INTERNAL_ERROR.value
    assert response.headers[TRACE_ID_HEADER] == trace_id
    envelope = _assert_error_body(
        body,
        code=ApiErrorCode.INTERNAL_ERROR.value,
        message=INTERNAL_ERROR_MESSAGE,
        trace_id=trace_id,
        detail=INTERNAL_ERROR_MESSAGE,
    )
    assert envelope.details is None
    assert "database password" not in str(body)
