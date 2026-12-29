"""Tests for the HTTP-only heartbeat scheduler worker."""

import asyncio
import json
import os
import stat
import subprocess
import sys
from itertools import product
from pathlib import Path
from textwrap import dedent

import httpx
import pytest

from services.orchestration.control_plane_worker.main import (
    ENDPOINT,
    HeartbeatWorker,
    WorkerConfig,
    backoff_delay,
    health_is_fresh,
    write_health_timestamp,
)


def worker_config(health_file: Path, **updates) -> WorkerConfig:
    values = {
        "base_url": "http://control-plane.test",
        "company_id": "cmp_test",
        "interval_seconds": 300,
        "timeout_seconds": 10,
        "internal_key": "internal-test-secret",
        "operator_token": "operator-test-secret",
        "health_file": health_file,
    }
    values.update(updates)
    return WorkerConfig(**values)


@pytest.mark.public
@pytest.mark.parametrize("api_key", ["", "fixture-api-key"])
def test_run_once_posts_scheduler_contract_with_configured_auth_headers(tmp_path, api_key):
    seen = {}

    def handler(request):
        seen["request"] = request
        return httpx.Response(200, json={"total": 0, "results": []})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            worker = HeartbeatWorker(worker_config(tmp_path / "health", api_key=api_key), client)
            assert await worker.run_once() == 0

    asyncio.run(scenario())
    request = seen["request"]
    assert request.method == "POST"
    assert request.url.path == ENDPOINT
    assert request.read() == b'{"company_id":"cmp_test","limit":500}'
    assert request.headers["X-Internal-Key"] == "internal-test-secret"
    assert request.headers["X-Control-Plane-Operator-Token"] == "operator-test-secret"
    assert request.headers.get("X-API-Key") == (api_key or None)
    health_file = tmp_path / "health"
    assert health_file.exists()
    assert stat.S_IMODE(health_file.stat().st_mode) == 0o600


@pytest.mark.public
def test_worker_retries_same_page_and_wraps_after_last_or_legacy_response(tmp_path):
    seen = []
    responses = iter(
        [
            httpx.Response(200, json={"total": 500, "next_cursor": "role-a"}),
            httpx.Response(503),
            httpx.Response(200, json={"total": 500, "next_cursor": 123}),
            httpx.Response(200, json={"total": 500, "next_cursor": "role-a"}),
            httpx.Response(200, json={"total": 20, "next_cursor": None}),
            httpx.Response(200, json={"total": 500, "next_cursor": "role-b"}),
            httpx.Response(200, json={"total": 120}),
            httpx.Response(200, json={"total": 0, "next_cursor": None}),
        ]
    )

    def handler(request):
        seen.append(request.read())
        return next(responses)

    async def scenario():
        health = tmp_path / "health"
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            worker = HeartbeatWorker(worker_config(health), client)
            assert await worker.run_once() == 500
            stamp = health.stat().st_mtime_ns
            with pytest.raises(httpx.HTTPStatusError):
                await worker.run_once()
            for _ in range(2):
                with pytest.raises(RuntimeError, match="invalid response"):
                    await worker.run_once()
            assert health.stat().st_mtime_ns == stamp
            for total in (20, 500, 120, 0):
                assert await worker.run_once() == total

    asyncio.run(scenario())
    first = b'{"company_id":"cmp_test","limit":500}'
    page_a = b'{"company_id":"cmp_test","limit":500,"cursor":"role-a"}'
    page_b = b'{"company_id":"cmp_test","limit":500,"cursor":"role-b"}'
    assert seen == [first, page_a, page_a, page_a, page_a, first, page_b, first]


@pytest.mark.public
def test_retry_uses_bounded_exponential_backoff_and_stops_without_sleep(tmp_path):
    assert backoff_delay(1, jitter=1.0) == 1
    assert backoff_delay(3, jitter=1.2) == pytest.approx(4.8)
    assert backoff_delay(20, jitter=1.2) == 300

    async def scenario():
        stop = asyncio.Event()

        def handler(_request):
            stop.set()
            return httpx.Response(503)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await HeartbeatWorker(worker_config(tmp_path / "health"), client).run(stop)

    asyncio.run(scenario())
    assert not (tmp_path / "health").exists()


@pytest.mark.public
def test_shutdown_waits_for_active_http_call_to_drain(tmp_path):
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()
        stop = asyncio.Event()

        async def handler(_request):
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"total": 1, "results": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = asyncio.create_task(
                HeartbeatWorker(worker_config(tmp_path / "health"), client).run(stop)
            )
            await entered.wait()
            stop.set()
            await asyncio.sleep(0)
            assert not task.done()
            release.set()
            await asyncio.wait_for(task, timeout=1)
        assert (tmp_path / "health").exists()

    asyncio.run(scenario())


@pytest.mark.public
def test_healthcheck_requires_recent_private_timestamp(tmp_path):
    path = tmp_path / "health"
    write_health_timestamp(path)
    assert health_is_fresh(path, max_age_seconds=10)
    assert not health_is_fresh(path, max_age_seconds=10, now=path.stat().st_mtime + 11)
    os.chmod(path, 0o644)
    assert not health_is_fresh(path, max_age_seconds=10)


@pytest.mark.public
@pytest.mark.parametrize("configured", [None, "", "http://ai-core:8000/"])
def test_worker_targets_configured_topology(monkeypatch, configured):
    monkeypatch.setenv("CONTROL_PLANE_COMPANY_ID", "cmp_test")
    monkeypatch.setenv("CONTROL_PLANE_WORKER_INTERNAL_KEY", "fixture-internal")
    monkeypatch.setenv("CONTROL_PLANE_WORKER_OPERATOR_TOKEN", "fixture-operator")
    if configured is None:
        monkeypatch.delenv("CONTROL_PLANE_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("CONTROL_PLANE_BASE_URL", configured)
    expected = "http://ai-core:8000" if configured else "http://cell:8000"
    assert WorkerConfig.from_env().base_url == expected


@pytest.mark.public
@pytest.mark.parametrize("api_key", [None, "fixture-api-key"])
@pytest.mark.parametrize(
    ("configured", "expected_base"),
    [
        (None, "http://cell:8000"),
        ("", "http://cell:8000"),
        ("https://control-plane.test/proxy/", "https://control-plane.test/proxy"),
    ],
    ids=["unset", "empty", "explicit"],
)
def test_worker_preserves_topology_and_cursor_across_response_histories(
    monkeypatch, tmp_path, configured, expected_base, api_key
):
    health = tmp_path / "health"
    monkeypatch.setenv("CONTROL_PLANE_COMPANY_ID", "cmp_test")
    monkeypatch.setenv("CONTROL_PLANE_WORKER_INTERNAL_KEY", "fixture-internal")
    monkeypatch.setenv("CONTROL_PLANE_WORKER_OPERATOR_TOKEN", "fixture-operator")
    monkeypatch.setenv("CONTROL_PLANE_WORKER_HEALTH_FILE", str(health))
    monkeypatch.setenv("CONTROL_PLANE_WORKER_INTERVAL_SECONDS", "60")
    monkeypatch.setenv("CONTROL_PLANE_WORKER_TIMEOUT_SECONDS", "30")
    if configured is None:
        monkeypatch.delenv("CONTROL_PLANE_BASE_URL", raising=False)
    else:
        monkeypatch.setenv("CONTROL_PLANE_BASE_URL", configured)
    if api_key is None:
        monkeypatch.delenv("PM_API_KEY", raising=False)
    else:
        monkeypatch.setenv("PM_API_KEY", api_key)
    config = WorkerConfig.from_env()
    target = f"{expected_base}/api/v1/control-plane/scheduler/heartbeats/run-once"
    events = ("advance", "terminal", "legacy", "status", "invalid")

    async def scenario():
        requests = []

        def handler(request):
            requests.append(request)
            return response

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for history in product(events, repeat=3):
                worker = HeartbeatWorker(config, client)
                cursor = None
                health_content = None
                # The final request observes the last generated transition.
                for step, event in enumerate((*history, "terminal")):
                    context = (history, step, event)
                    candidate = f"role-{step}"
                    payloads = {
                        "advance": {"total": 500, "next_cursor": candidate},
                        "terminal": {"total": 0, "next_cursor": None},
                        "legacy": {"total": 20},
                        "status": {"total": 500, "next_cursor": candidate},
                        "invalid": {"total": 500, "next_cursor": 123},
                    }
                    payload = payloads[event]
                    response = httpx.Response(503 if event == "status" else 200, json=payload)
                    expected_body = {"company_id": "cmp_test", "limit": 500}
                    if cursor is not None:
                        expected_body["cursor"] = cursor

                    error = {"status": httpx.HTTPStatusError, "invalid": RuntimeError}.get(event)
                    if error is None:
                        assert await worker.run_once() == payload["total"], context
                        cursor = candidate if event == "advance" else None
                        assert health.stat().st_mtime_ns > 0, context
                        health_content = health.read_bytes()
                        # A stale timestamp makes each health refresh observable.
                        os.utime(health, ns=(0, 0))
                    else:
                        with pytest.raises(error):
                            await worker.run_once()
                        if health_content is None:
                            assert not health.exists(), context
                        else:
                            assert health.stat().st_mtime_ns == 0, context
                            assert health.read_bytes() == health_content, context
                    if health_content is not None:
                        assert stat.S_IMODE(health.stat().st_mode) == 0o600, context

                    assert len(requests) == 1, context
                    request = requests.pop()
                    assert request.method == "POST", context
                    assert str(request.url) == target, context
                    assert json.loads(request.read()) == expected_body, context
                    assert request.headers["X-Internal-Key"] == "fixture-internal", context
                    assert request.headers["X-Control-Plane-Operator-Token"] == "fixture-operator", context
                    assert request.headers.get("X-API-Key") == (api_key or None), context
                health.unlink()

    asyncio.run(scenario())


@pytest.mark.public
def test_environment_configuration_requires_secrets_and_valid_bounds(monkeypatch, tmp_path):
    monkeypatch.setenv("CONTROL_PLANE_COMPANY_ID", "cmp_test")
    monkeypatch.setenv("CONTROL_PLANE_WORKER_INTERNAL_KEY", "test-internal-key")
    monkeypatch.setenv("CONTROL_PLANE_WORKER_OPERATOR_TOKEN", "test-operator-token")
    monkeypatch.setenv("CONTROL_PLANE_WORKER_HEALTH_FILE", str(tmp_path / "health"))
    assert WorkerConfig.from_env().company_id == "cmp_test"

    monkeypatch.delenv("CONTROL_PLANE_WORKER_OPERATOR_TOKEN")
    with pytest.raises(ValueError, match="both worker credentials"):
        WorkerConfig.from_env()


@pytest.mark.public
def test_worker_logs_do_not_include_credentials(caplog, tmp_path):
    async def scenario():
        stop = asyncio.Event()

        def handler(_request):
            stop.set()
            return httpx.Response(503, text="body includes secret")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await HeartbeatWorker(worker_config(tmp_path / "health"), client).run(stop)

    asyncio.run(scenario())
    assert "internal-test-secret" not in caplog.text
    assert "operator-test-secret" not in caplog.text
    assert "body includes secret" not in caplog.text


@pytest.mark.public
def test_worker_startup_suppresses_httpx_url_logs_without_shared_logger():
    script = dedent("""
        import sys
        from unittest.mock import patch
        import httpx
        import services.orchestration.control_plane_worker.main as worker

        async def serve(config):
            transport = httpx.MockTransport(lambda request: httpx.Response(200))
            async with httpx.AsyncClient(transport=transport) as client:
                response = await client.get("https://worker.invalid/path-marker?query-marker=opaque")
                worker.LOGGER.warning("safe worker status %d", response.status_code)

        with patch.object(worker.WorkerConfig, "from_env"):
            worker.serve = serve
            assert worker.main() == 0
            assert "shared.utils.logger" not in sys.modules
    """)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "LOG_LEVEL": "DEBUG"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0
    logs = result.stdout + result.stderr
    assert "safe worker status 200" in logs
    for marker in ("worker.invalid", "path-marker", "query-marker"):
        assert marker not in logs
