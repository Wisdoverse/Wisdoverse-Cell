"""Smoke tests for the Rust gateway and requirement manager.

Run the Compose stack with make docker-test.
Set INTEGRATION_TEST=1 to require running services outside Compose.
Set INTEGRATION_WECOM_VERIFICATION_MODE=configured to check a configured WeCom gateway.
"""

import os
import time

import pytest
import requests


def _services_available() -> bool:
    """Check if required services are available for testing."""
    gateway_url = os.environ.get("GATEWAY_URL", "http://localhost:8080")
    ai_core_url = os.environ.get("AI_CORE_URL", "http://localhost:8000")

    try:
        # Quick check with short timeout
        gateway_response = requests.get(f"{gateway_url}/health", timeout=2)
        ai_core_response = requests.get(f"{ai_core_url}/health", timeout=2)
        return gateway_response.status_code == 200 and ai_core_response.status_code == 200
    except requests.exceptions.RequestException:
        return False


def _integration_mode() -> bool:
    """Check if we're running in integration test mode."""
    return os.environ.get("INTEGRATION_TEST") == "1" or os.environ.get("DOCKER_INTEGRATION") == "1"


# Skip all tests if not in integration mode and services not available
pytestmark = pytest.mark.skipif(
    not _integration_mode() and not _services_available(),
    reason="Integration tests require INTEGRATION_TEST=1 or running services",
)

GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://localhost:8080")
AI_CORE_URL = os.environ.get("AI_CORE_URL", "http://localhost:8000")
AI_CORE_HEADERS = {"X-API-Key": os.environ.get("PM_API_KEY", "test-pm-api-key")}
REQUEST_TIMEOUT = 5


def wait_for_service(url: str, timeout: int = 60) -> bool:
    """Wait for a service to be ready."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            resp = requests.get(f"{url}/health", timeout=REQUEST_TIMEOUT)
            if resp.status_code == 200:
                return True
        except requests.exceptions.RequestException:
            pass
        time.sleep(1)
    return False


class TestServiceHealth:
    """Test that all services are healthy."""

    def test_gateway_health(self):
        """Gateway should be healthy."""
        assert wait_for_service(GATEWAY_URL), "Gateway did not become healthy"

    def test_gateway_reaches_requirement_service(self):
        resp = requests.get(f"{GATEWAY_URL}/ready", timeout=REQUEST_TIMEOUT)
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        health = data["services"]["requirement_service"]
        assert health.startswith("healthy: ") and health.removeprefix("healthy: ").strip()

    def test_requirements_capability_health(self):
        """Requirements capability should be healthy."""
        assert wait_for_service(AI_CORE_URL), "Requirements capability did not become healthy"


class TestGatewayRoutes:
    """Test Gateway HTTP routes."""

    def test_feishu_webhook_verification(self):
        """Feishu webhook verification endpoint should respond."""
        # Feishu sends URL verification challenge
        resp = requests.post(
            f"{GATEWAY_URL}/api/feishu/webhook",
            json={
                "type": "url_verification",
                "challenge": "test-challenge-token",
            },
            headers={"Content-Type": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
        # Should return the challenge
        assert resp.status_code == 200
        data = resp.json()
        assert data.get("challenge") == "test-challenge-token"

    def test_wecom_webhook_verification(self):
        """Check readiness or reject an invalid verification signature."""
        mode = os.environ.get("INTEGRATION_WECOM_VERIFICATION_MODE", "disabled")
        expected = {
            "disabled": (503, "wecom is not configured"),
            "configured": (403, "verification failed"),
        }
        assert mode in expected, (
            "Use disabled or configured for INTEGRATION_WECOM_VERIFICATION_MODE"
        )
        expected_status, expected_body = expected[mode]

        resp = requests.get(
            f"{GATEWAY_URL}/api/wecom/webhook",
            params={
                "msg_signature": "test",
                "timestamp": "12345",
                "nonce": "67890",
                "echostr": "test-echostr",
            },
            timeout=REQUEST_TIMEOUT,
        )
        assert (resp.status_code, resp.text) == (expected_status, expected_body)
        assert resp.headers["Content-Type"].split(";", 1)[0] == "text/plain"


class TestRequirementManagerAPI:
    """Test requirement manager agent API endpoints."""

    def test_requirements_list(self):
        resp = requests.get(
            f"{AI_CORE_URL}/api/v1/requirements",
            headers=AI_CORE_HEADERS,
            timeout=REQUEST_TIMEOUT,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data["items"], list)
        assert data["page"] == 1
        assert data["page_size"] == 20
        assert isinstance(data["total"], int) and data["total"] >= len(data["items"])

    def test_stats_endpoint(self):
        resp = requests.get(
            f"{AI_CORE_URL}/api/v1/stats",
            headers=AI_CORE_HEADERS,
            timeout=REQUEST_TIMEOUT,
        )
        assert resp.status_code == 200
        data = resp.json()
        counts = data["requirements_by_status"]
        assert isinstance(counts, dict)
        assert all(isinstance(count, int) and count >= 0 for count in counts.values())
        assert isinstance(data["total_meetings"], int)
        assert isinstance(data["unprocessed_meetings"], int)
        assert 0 <= data["unprocessed_meetings"] <= data["total_meetings"]
        count = data["vector_store_count"]
        assert count is None or isinstance(count, int) and count >= 0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
