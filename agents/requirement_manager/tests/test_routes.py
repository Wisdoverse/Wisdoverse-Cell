import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient


@pytest.mark.asyncio
async def test_requirement_manager_uses_shared_http_stack() -> None:
    from agents.requirement_manager.app.main import app
    from shared.middleware import (
        AccessLogMiddleware,
        APIKeyMiddleware,
        RateLimitMiddleware,
        RequestTracingMiddleware,
        SecurityHeadersMiddleware,
    )

    assert {
        AccessLogMiddleware,
        APIKeyMiddleware,
        RateLimitMiddleware,
        RequestTracingMiddleware,
        SecurityHeadersMiddleware,
    } <= {middleware.cls for middleware in app.user_middleware}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/metrics", headers={"X-Trace-ID": "test-trace"})

    assert response.status_code == 200
    assert response.headers["X-Trace-ID"] == "test-trace"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "# HELP wisdoverse_cell_http_requests_total" in response.text
    assert "# HELP wisdoverse_cell_http_request_duration_seconds" in response.text


@pytest.mark.asyncio
async def test_api_info_returns_correct_name():
    from agents.requirement_manager.app.routes import api_info_router

    app = FastAPI()
    app.include_router(api_info_router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/api/v1")
    assert r.status_code == 200
    assert r.json()["name"] == "Requirement Manager Agent"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE", "PATCH"])
@pytest.mark.parametrize(
    ("request_path", "expected_path"),
    [
        ("/api", "/api/v1"),
        ("/api/", "/api/v1"),
        ("/api///", "/api/v1"),
        ("/api//meetings/status", "/api/v1/meetings/status"),
        ("/api/v1", "/api/v1"),
        ("/api/requirements", "/api/v1/requirements"),
        ("/api/v1/requirements", "/api/v1/requirements"),
    ],
)
async def test_api_v1_redirect(method: str, request_path: str, expected_path: str):
    from agents.requirement_manager.app.routes import api_v1_redirect_router

    app = FastAPI()
    app.include_router(api_v1_redirect_router)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", follow_redirects=False
    ) as c:
        for query in ("", "?tag=first&tag=second&empty=", "?encoded=%2F%26&plus=a+b"):
            response = await c.request(method, f"{request_path}{query}")
            assert response.status_code == 307
            assert response.headers["location"] == f"http://test{expected_path}{query}"
