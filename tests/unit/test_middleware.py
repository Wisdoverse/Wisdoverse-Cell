"""Unit tests for shared HTTP middleware."""

from unittest.mock import AsyncMock, Mock, patch

import pytest
import redis.asyncio
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request
from structlog import wrap_logger
from structlog.testing import LogCapture

from shared import middleware as _middleware_mod
from shared.api import ERROR_CODE_HEADER, TRACE_ID_HEADER, ApiErrorCode
from shared.middleware import internal_auth as _internal_auth_mod


def _make_app():
    app = FastAPI()

    @app.get("/test")
    async def t():
        return {"ok": True}

    @app.get("/health")
    async def h():
        return {"status": "alive"}

    from shared.middleware import APIKeyMiddleware

    app.add_middleware(APIKeyMiddleware)
    return app


def _make_request(headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1"))
        for key, value in (headers or {}).items()
    ]
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw_headers})


@pytest.fixture(autouse=True)
def reset_middleware_state():
    """Reset class-level state before each test."""
    from shared.middleware import APIKeyMiddleware

    APIKeyMiddleware._auth_disabled_logged = False
    APIKeyMiddleware._auth_misconfigured_logged = False
    yield
    APIKeyMiddleware._auth_disabled_logged = False
    APIKeyMiddleware._auth_misconfigured_logged = False


def test_api_key_valid():
    with patch.object(_middleware_mod, "settings") as mock_settings:
        mock_settings.pm_api_key = "test-key"
        app = _make_app()
        client = TestClient(app)
        resp = client.get("/test", headers={"X-API-Key": "test-key"})
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}


def test_api_key_invalid():
    with patch.object(_middleware_mod, "settings") as mock_settings:
        mock_settings.pm_api_key = "test-key"
        app = _make_app()
        client = TestClient(app)
        resp = client.get(
            "/test",
            headers={"X-API-Key": "wrong-key", "X-Trace-ID": "trace-api-key"},
        )
        assert resp.status_code == 401
        assert resp.headers[ERROR_CODE_HEADER] == ApiErrorCode.API_KEY_INVALID_OR_MISSING.value
        assert resp.headers[TRACE_ID_HEADER] == "trace-api-key"
        assert resp.json()["detail"] == "Invalid or missing API key"
        assert resp.json()["code"] == ApiErrorCode.API_KEY_INVALID_OR_MISSING.value


def test_api_key_missing():
    with patch.object(_middleware_mod, "settings") as mock_settings:
        mock_settings.pm_api_key = "test-key"
        app = _make_app()
        client = TestClient(app)
        resp = client.get("/test")
        assert resp.status_code == 401
        assert resp.headers[ERROR_CODE_HEADER] == ApiErrorCode.API_KEY_INVALID_OR_MISSING.value
        assert resp.headers[TRACE_ID_HEADER]
        assert resp.json()["detail"] == "Invalid or missing API key"
        assert resp.json()["code"] == ApiErrorCode.API_KEY_INVALID_OR_MISSING.value


def test_api_key_skip_health():
    with patch.object(_middleware_mod, "settings") as mock_settings:
        mock_settings.pm_api_key = "test-key"
        app = _make_app()
        client = TestClient(app)
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "alive"}


def test_api_key_skip_external_platform_webhooks():
    with patch.object(_middleware_mod, "settings") as mock_settings:
        mock_settings.pm_api_key = "test-key"
        app = _make_app()

        @app.post("/api/feishu/webhook")
        async def feishu_webhook():
            return {"status": "signed-by-platform"}

        @app.post("/api/wecom/webhook")
        async def wecom_webhook():
            return {"status": "signed-by-platform"}

        client = TestClient(app)

        feishu = client.post("/api/feishu/webhook")
        wecom = client.post("/api/wecom/webhook")

        assert feishu.status_code == 200
        assert wecom.status_code == 200


def test_api_key_disabled_allows_all():
    with patch.object(_middleware_mod, "settings") as mock_settings:
        mock_settings.pm_api_key = ""
        mock_settings.app_env = "development"
        app = _make_app()
        client = TestClient(app)
        resp = client.get("/test")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}


def test_api_key_disabled_logs_once():
    with (
        patch.object(_middleware_mod, "settings") as mock_settings,
        patch.object(_middleware_mod, "logger") as mock_logger,
    ):
        mock_settings.pm_api_key = ""
        mock_settings.app_env = "development"
        app = _make_app()
        client = TestClient(app)

        # First request should trigger the warning
        client.get("/test")
        # Second request should NOT trigger it again
        client.get("/test")

        warning_calls = [
            c
            for c in mock_logger.warning.call_args_list
            if c.args and c.args[0] == "api_key_auth_disabled"
        ]
        assert len(warning_calls) == 1


def test_api_key_empty_fails_closed_in_production():
    with patch.object(_middleware_mod, "settings") as mock_settings:
        mock_settings.pm_api_key = ""
        mock_settings.app_env = "production"
        app = _make_app()
        client = TestClient(app)
        resp = client.get("/test")
        assert resp.status_code == 503
        assert (
            resp.headers[ERROR_CODE_HEADER]
            == ApiErrorCode.API_KEY_AUTH_NOT_CONFIGURED.value
        )
        assert resp.json()["detail"] == "API key authentication is not configured"
        assert resp.json()["code"] == ApiErrorCode.API_KEY_AUTH_NOT_CONFIGURED.value


def test_api_key_empty_still_skips_health_in_production():
    with patch.object(_middleware_mod, "settings") as mock_settings:
        mock_settings.pm_api_key = ""
        mock_settings.app_env = "production"
        app = _make_app()
        client = TestClient(app)
        resp = client.get("/health")
        assert resp.status_code == 200


@pytest.mark.parametrize(
    ("operation", "event"),
    [("ping", "rate_limit_redis_unavailable"), ("incr", "rate_limit_redis_error")],
)
def test_rate_limit_redis_failure_uses_safe_log(monkeypatch, operation, event):
    marker = "FixtureRedisError"
    client = Mock(ping=AsyncMock(), incr=AsyncMock(return_value=2))
    getattr(client, operation).side_effect = RuntimeError(marker)
    monkeypatch.setattr(redis.asyncio, "from_url", Mock(return_value=client))
    monkeypatch.setattr(_middleware_mod.settings, "pm_api_key", "FixtureKey")
    monkeypatch.setattr(_middleware_mod.settings, "rate_limit_requests", 10)
    capture = LogCapture()
    monkeypatch.setattr(_middleware_mod, "logger", wrap_logger(None, processors=[capture]))
    app = _make_app()
    app.add_middleware(_middleware_mod.RateLimitMiddleware)

    with TestClient(app) as http:
        response = http.get("/test", headers={"X-API-Key": "FixtureKey"})

    assert response.status_code == 200
    entry = next(entry for entry in capture.entries if entry["event"] == event)
    if marker in repr(entry):
        pytest.fail("Redis failure log includes exception text", pytrace=False)
    assert entry.get("error_type") == "RuntimeError"


@pytest.mark.asyncio
async def test_internal_key_empty_fails_closed_in_production():
    with patch.object(_internal_auth_mod, "settings") as mock_settings:
        mock_settings.internal_service_key = ""
        mock_settings.app_env = "production"
        with pytest.raises(HTTPException) as exc_info:
            await _internal_auth_mod.verify_internal_key(_make_request())
        assert exc_info.value.status_code == 503
        assert (
            exc_info.value.headers["X-Error-Code"]
            == ApiErrorCode.INTERNAL_AUTH_NOT_CONFIGURED.value
        )


@pytest.mark.asyncio
async def test_internal_key_mismatch_sets_error_code():
    with patch.object(_internal_auth_mod, "settings") as mock_settings:
        mock_settings.internal_service_key = "secret-key"
        mock_settings.app_env = "production"
        with pytest.raises(HTTPException) as exc_info:
            await _internal_auth_mod.verify_internal_key(
                _make_request({"X-Internal-Key": "wrong"})
            )
        assert exc_info.value.status_code == 401
        assert exc_info.value.detail == "Unauthorized"
        assert (
            exc_info.value.headers["X-Error-Code"]
            == ApiErrorCode.INTERNAL_AUTH_UNAUTHORIZED.value
        )


@pytest.mark.asyncio
async def test_internal_key_empty_allows_dev_mode():
    with patch.object(_internal_auth_mod, "settings") as mock_settings:
        mock_settings.internal_service_key = ""
        mock_settings.app_env = "development"
        assert await _internal_auth_mod.verify_internal_key(_make_request()) is None
