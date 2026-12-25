"""Measure successful Requirement Manager HTTP operations.

Use the E2E infrastructure and mock the LLM and vector index writes.
"""

import asyncio
from itertools import count

import pytest

pytest.importorskip("pytest_benchmark")
pytestmark = [pytest.mark.benchmark, pytest.mark.usefixtures("isolated_vector_index")]

# Expose the client, its isolation fixtures, and benchmark inputs in this module.
from agents.requirement_manager.tests.e2e import conftest as http_fixtures

client = http_fixtures.client
test_db = http_fixtures.test_db
test_event_bus = http_fixtures.test_event_bus
mock_llm = http_fixtures.mock_llm
sample_meeting_content = http_fixtures.sample_meeting_content
_isolate_module_pools = http_fixtures._isolate_module_pools
isolated_vector_index = http_fixtures.isolated_vector_index

REQUIREMENTS_PATH = "/api/v1/requirements"
REVIEWER = "benchmark-reviewer"
READ_ROUNDS = 20  # Keep requests below the per-client rate limit.
WRITE_ROUNDS = 5


def run_async(coro):
    """Run on the same event loop as the async fixtures."""
    return asyncio.get_event_loop().run_until_complete(coro)


async def request_json(client, method, path, **kwargs):
    response = await client.request(method, path, follow_redirects=False, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


async def upload_meeting(client, content, title):
    result = await request_json(
        client, "POST", "/api/v1/ingest/upload", json={"content": content, "title": title}
    )
    assert result["status"] == "ok"
    assert result["meeting_id"].startswith("mtg_")
    assert result["requirements_extracted"] > 0
    assert result["questions_generated"] >= 0
    return result


async def list_requirements(client, *, page_size=20, status=None):
    params = {"page": 1, "page_size": page_size}
    if status is not None:
        params["status"] = status
    result = await request_json(client, "GET", REQUIREMENTS_PATH, params=params)
    assert result["page"] == 1
    assert result["page_size"] == page_size
    assert len(result["items"]) == min(result["total"], page_size)
    return result


async def resolve_pending_requirements(client, meeting_counts):
    items = (await list_requirements(client, page_size=100, status="pending"))["items"]
    pending = []
    for meeting_id, expected_count in meeting_counts.items():
        matches = [item for item in items if meeting_id in item["source_meeting_ids"]]
        assert len(matches) == expected_count, meeting_id
        pending.extend(matches)
    assert all(item["status"] == "pending" and item["id"].startswith("req_") for item in pending)
    assert len({item["id"] for item in pending}) == len(pending)
    return pending


async def seed_pending_requirements(client, content, *, meetings=1):
    meeting_counts = {}
    for number in range(meetings):
        title = f"Benchmark meeting {number}"
        result = await upload_meeting(client, f"{title}\n{content}", title)
        assert result["meeting_id"] not in meeting_counts
        meeting_counts[result["meeting_id"]] = result["requirements_extracted"]
    return await resolve_pending_requirements(client, meeting_counts)


async def confirm_requirement(client, requirement_id):
    result = await request_json(
        client,
        "PUT",
        f"{REQUIREMENTS_PATH}/{requirement_id}/confirm",
        json={"confirmed_by": REVIEWER},
    )
    assert result["id"] == requirement_id
    assert result["status"] == "confirmed"
    assert result["confirmed_by"] == REVIEWER


class TestAPILatencyBenchmarks:
    def test_health_check_latency(self, client, benchmark):
        async def check_health():
            result = await request_json(client, "GET", "/health")
            assert result["status"] == "alive"

        benchmark.pedantic(lambda: run_async(check_health()), rounds=READ_ROUNDS)

    def test_api_info_latency(self, client, benchmark):
        async def get_api_info():
            result = await request_json(client, "GET", "/api/v1")
            assert result["api_version"] == "v1"
            assert REQUIREMENTS_PATH in result["endpoints"]["requirements"]

        benchmark.pedantic(lambda: run_async(get_api_info()), rounds=READ_ROUNDS)

    def test_requirements_list_empty_latency(self, client, benchmark):
        async def list_empty():
            result = await list_requirements(client)
            assert result["total"] == 0
            assert result["items"] == []

        benchmark.pedantic(lambda: run_async(list_empty()), rounds=READ_ROUNDS)

    def test_requirements_list_with_data_latency(
        self, client, mock_llm, sample_meeting_content, benchmark
    ):
        pending = run_async(seed_pending_requirements(client, sample_meeting_content, meetings=4))
        expected_ids = {item["id"] for item in pending}

        async def list_populated():
            result = await list_requirements(client)
            assert result["total"] == len(expected_ids)
            assert {item["id"] for item in result["items"]} == expected_ids

        benchmark.pedantic(lambda: run_async(list_populated()), rounds=READ_ROUNDS)

    def test_requirement_detail_latency(self, client, mock_llm, sample_meeting_content, benchmark):
        expected = run_async(seed_pending_requirements(client, sample_meeting_content))[0]

        async def get_detail():
            result = await request_json(client, "GET", f"{REQUIREMENTS_PATH}/{expected['id']}")
            assert result["id"] == expected["id"]
            assert result["title"] == expected["title"]
            assert result["source_meeting_ids"] == expected["source_meeting_ids"]
            assert result["status"] == "pending"

        benchmark.pedantic(lambda: run_async(get_detail()), rounds=READ_ROUNDS)

    def test_requirements_filter_latency(self, client, mock_llm, sample_meeting_content, benchmark):
        pending = run_async(seed_pending_requirements(client, sample_meeting_content))
        confirmed, *remaining = pending
        expected_ids = {item["id"] for item in remaining}
        assert expected_ids
        run_async(confirm_requirement(client, confirmed["id"]))

        async def list_pending():
            result = await list_requirements(client, status="pending")
            assert result["total"] == len(expected_ids)
            assert {item["id"] for item in result["items"]} == expected_ids
            assert all(item["status"] == "pending" for item in result["items"])

        benchmark.pedantic(lambda: run_async(list_pending()), rounds=READ_ROUNDS)


class TestUploadBenchmarks:
    def test_meeting_upload_latency(self, client, mock_llm, sample_meeting_content, benchmark):
        numbers = count(1)
        meeting_counts = {}

        def prepare_upload():
            title = f"Upload benchmark {next(numbers)}"
            return (f"{title}\n{sample_meeting_content}", title), {}

        def upload(content, title):
            result = run_async(upload_meeting(client, content, title))
            assert result["meeting_id"] not in meeting_counts
            meeting_counts[result["meeting_id"]] = result["requirements_extracted"]

        benchmark.pedantic(upload, setup=prepare_upload, rounds=WRITE_ROUNDS)
        run_async(resolve_pending_requirements(client, meeting_counts))


class TestConfirmRejectBenchmarks:
    def test_confirm_latency(self, client, mock_llm, sample_meeting_content, benchmark):
        pending = run_async(seed_pending_requirements(client, sample_meeting_content, meetings=3))
        assert len(pending) >= WRITE_ROUNDS
        pending_ids = iter(item["id"] for item in pending)

        def prepare_confirmation():
            return (next(pending_ids),), {}

        benchmark.pedantic(
            lambda requirement_id: run_async(confirm_requirement(client, requirement_id)),
            setup=prepare_confirmation,
            rounds=WRITE_ROUNDS,
        )


class TestExportBenchmarks:
    def test_prd_export_latency(self, client, mock_llm, sample_meeting_content, benchmark):
        pending = run_async(seed_pending_requirements(client, sample_meeting_content))
        confirmed = pending[:-1]
        assert confirmed
        for item in confirmed:
            run_async(confirm_requirement(client, item["id"]))
        expected_prd = (http_fixtures.FIXTURES_DIR / "generate_prd.json").read_text().strip()

        async def export_prd():
            result = await request_json(
                client, "GET", "/api/v1/export/prd", params={"status": "confirmed"}
            )
            assert result["requirements_count"] == len(confirmed)
            assert result["format"] == "markdown"
            assert result["content"] == expected_prd

        benchmark.pedantic(lambda: run_async(export_prd()), rounds=READ_ROUNDS)
