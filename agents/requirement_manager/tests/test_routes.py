import json
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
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


@pytest_asyncio.fixture
async def routing_client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    from agents.requirement_manager.app.main import app
    from shared.config import settings
    from shared.middleware import RateLimitMiddleware

    api_key = "synthetic-requirement-manager-key"
    monkeypatch.setattr(settings, "pm_api_key", api_key)
    monkeypatch.setattr(RateLimitMiddleware, "_get_redis", AsyncMock(return_value=None))
    # Each client needs its own in-memory rate limit window.
    monkeypatch.setattr(app, "middleware_stack", None)
    async with AsyncClient(
        transport=ASGITransport(app=app, client=("192.0.2.1", 0)),
        base_url="http://test",
        headers={"X-API-Key": api_key},
    ) as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE", "PATCH"])
@pytest.mark.parametrize(
    ("request_path", "expected_path"),
    [
        ("/api", "/api/v1"),
        ("/api/", "/api/v1"),
        ("/api///", "/api/v1"),
        ("/api//meetings/status", "/api/v1/meetings/status"),
        ("/api/requirements", "/api/v1/requirements"),
        ("/api/v10/requirements", "/api/v1/v10/requirements"),
        ("/api//v1/requirements", "/api/v1/requirements"),
    ],
)
async def test_api_v1_redirect(
    routing_client: AsyncClient, method: str, request_path: str, expected_path: str
) -> None:
    for query in ("", "?tag=first&tag=second&empty=", "?path=x&encoded=%2F%26&plus=a+b"):
        response = await routing_client.request(method, request_path + query)
        assert response.status_code == 307
        assert response.headers["location"] == f"http://test{expected_path}{query}"


@pytest.mark.parametrize("method", ["get", "post", "put", "delete", "patch"])
@pytest.mark.parametrize("path", ["/api", "/api/", "/api/{path}"])
def test_api_v1_redirect_openapi_response(path: str, method: str) -> None:
    from agents.requirement_manager.app.main import app

    responses = app.openapi()["paths"][path][method]["responses"]
    assert set(responses) == {"307", "422"}
    redirect = responses["307"]
    assert redirect["headers"]["Location"]["schema"] == {"type": "string"}
    assert "content" not in redirect


@pytest.mark.parametrize("path", ["/api", "/api/", "/api/{path}"])
def test_api_v1_redirect_openapi_operation_ids_match_snapshot(path: str) -> None:
    from agents.requirement_manager.app.main import app

    snapshot = Path(__file__).resolve().parents[3] / "docs/api/openapi/requirement-manager-v1.json"
    published_operations = json.loads(snapshot.read_text(encoding="utf-8"))["paths"][path]
    live_operations = app.openapi()["paths"][path]

    assert {method: operation["operationId"] for method, operation in live_operations.items()} == {
        method: operation["operationId"] for method, operation in published_operations.items()
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api", "/api/", "/api/requirements"])
async def test_api_v1_redirect_preserves_allowed_methods(
    routing_client: AsyncClient, path: str
) -> None:
    canonical = await routing_client.options("/api/v1")
    assert canonical.status_code == 405
    framework_methods = set(canonical.headers["allow"].split(", "))

    response = await routing_client.options(path)
    assert response.status_code == 405
    assert set(response.headers["allow"].split(", ")) == framework_methods | {
        "GET", "POST", "PUT", "DELETE", "PATCH"
    }

    head = await routing_client.head(path)
    assert head.status_code == (307 if "HEAD" in framework_methods else 405)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE", "PATCH"])
@pytest.mark.parametrize(
    "identifier", ["req%3Fpart", "req%23part", "req%253Fpart", "req%20%E4%B8%AD+part"]
)
async def test_api_v1_redirect_preserves_encoded_identifier(
    routing_client: AsyncClient, method: str, identifier: str
) -> None:
    expected = f"http://test/api/v1/requirements/{identifier}"
    for query in ("", "?tag=first&tag=second&empty=", "?encoded=%3F%23%26&plus=a+b"):
        response = await routing_client.request(method, f"/api/requirements/{identifier}{query}")
        assert response.status_code == 307
        assert response.headers["location"] == expected + query


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE", "PATCH"])
async def test_canonical_routes_keep_framework_responses(
    routing_client: AsyncClient, method: str
) -> None:
    for path in ("/api/v1", "/api/v1/"):
        response = await routing_client.request(method, path, follow_redirects=True)
        assert [hop.status_code for hop in response.history] == ([307] if path.endswith("/") else [])
        assert response.request.url.path == "/api/v1"
        if method == "GET":
            assert response.status_code == 200
            assert response.json()["name"] == "Requirement Manager Agent"
        else:
            assert response.status_code == 405
            allowed = response.headers["allow"].split(", ")
            assert "GET" in allowed
            assert method not in allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE", "PATCH"])
async def test_missing_v1_routes_stop_after_legacy_redirect(
    routing_client: AsyncClient, method: str
) -> None:
    query = "?tag=first&tag=second&empty="
    for path in ("/api/v1/ai/requirements", "/api/v1/ai/requirements/", "/api/ai/requirements"):
        response = await routing_client.request(
            method, path + query, content=b"synthetic", follow_redirects=True
        )
        assert response.status_code == 404
        assert "location" not in response.headers
        assert [hop.status_code for hop in response.history] == (
            [307] if path.startswith("/api/ai/") else []
        )
        assert response.request.method == method
        assert await response.request.aread() == b"synthetic"
        assert response.request.url.query == query[1:].encode()
