"""Loopback acceptance for the real heartbeat worker and PostgreSQL owner."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import signal
import socket
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypeVar
from uuid import uuid4

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from services.orchestration.control_plane_worker.main import ENDPOINT
from shared.config import settings
from shared.control_plane.api import create_control_plane_router
from shared.control_plane.execution_models import ExecutionLeaseTable, ExecutionReservationTable
from shared.control_plane.outcome_models import OutcomeAcceptanceTable
from shared.control_plane.tables import control_plane_metadata
from shared.protocols.executor import ExecutorRequest

COMPANY = "cmp_recurring_worker"
ROLE = "recurring-report"
PREFIX = "/api/v1/control-plane"
HEARTBEAT_SECONDS = 60
COST = 0.02
CEILING = 0.10
INTERNAL_KEY = "local-recurring-internal"
WORKER = "local-recurring-worker"
OPERATOR = "local-recurring-operator"
REVIEWER = "local-outcome-reviewer"
SETUP = "local-recurring-setup"
WORKER_ACTOR = "heartbeat-worker"
OPERATOR_ACTOR = "recurring-operator"
REVIEWER_ACTOR = "outcome-reviewer"
T = TypeVar("T")


def _headers(token: str) -> dict[str, str]:
    return {"X-Internal-Key": INTERNAL_KEY, "X-Control-Plane-Operator-Token": token}


def _grants() -> str:
    return json.dumps(
        [
            {
                "actor_id": actor_id,
                "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                "companies": companies,
                "scopes": scopes,
            }
            for actor_id, token, companies, scopes in (
                (WORKER_ACTOR, WORKER, [COMPANY], ["work:execute"]),
                (OPERATOR_ACTOR, OPERATOR, [COMPANY], ["control-plane:read", "approval:resolve", "execution:recover"]),
                (REVIEWER_ACTOR, REVIEWER, [COMPANY], ["work:write"]),
                ("recurring-fixture-setup", SETUP, ["*"], ["company:directory", "work:write", "agent:write", "budget:write"]),
            )
        ]
    )


async def _eventually(
    read: Callable[[], Awaitable[T]],
    is_ready: Callable[[T], bool],
    *,
    reason: str,
    timeout: float = 15,
) -> T:
    result = await read()
    try:
        async with asyncio.timeout(timeout):
            while not is_ready(result):
                await asyncio.sleep(0.1)
                result = await read()
    except TimeoutError:
        pytest.fail(f"{reason}. Last observation: {result!r}")
    return result


@asynccontextmanager
async def _process(
    *command: str,
    env: dict[str, str],
    log_path: Path,
    pass_fds: tuple[int, ...] = (),
) -> AsyncIterator[asyncio.subprocess.Process]:
    with log_path.open("wb") as log:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            *command,
            env=env,
            stdout=log,
            stderr=asyncio.subprocess.STDOUT,
            pass_fds=pass_fds,
        )
        try:
            yield process
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except TimeoutError:
                    process.kill()
                    await process.wait()


async def _wait_for_tick(
    process: asyncio.subprocess.Process, health: Path, *, after_ns: int = 0
) -> None:
    async def health_time() -> int:
        assert process.returncode is None, health.with_suffix(".log").read_text()
        try:
            observed = health.stat()
        except FileNotFoundError:
            return 0
        assert observed.st_mode & 0o777 == 0o600
        return observed.st_mtime_ns

    await _eventually(
        health_time, lambda stamp: stamp > after_ns, reason=f"Worker {process.pid} missed a tick"
    )


@dataclass
class Runtime:
    directory: Path
    database_url: str
    schema: str
    sessions: async_sessionmaker[AsyncSession]
    executor_url: str
    release_response: asyncio.Event
    client: httpx.AsyncClient

    @property
    def effects(self) -> list[dict]:
        path = self.directory / "reports.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    @asynccontextmanager
    async def api(self, name: str) -> AsyncIterator[tuple[str, asyncio.subprocess.Process]]:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
            fd = listener.fileno()
            log = self.directory / f"{name}.log"
            async with _process(
                "-m", "tests.integration.test_recurring_worker_runtime", str(fd),
                env={
                    **os.environ,
                    "NO_PROXY": "127.0.0.1",
                    "no_proxy": "127.0.0.1",
                    "RECURRING_FIXTURE_DATABASE_URL": self.database_url,
                    "RECURRING_FIXTURE_SCHEMA": self.schema,
                    "RECURRING_FIXTURE_EXECUTOR_URL": self.executor_url,
                },
                log_path=log,
                pass_fds=(fd,),
            ) as process:
                listener.close()

                async def health_pid() -> int:
                    assert process.returncode is None, log.read_text()
                    try:
                        response = await self.client.get(f"{base_url}/fixture-health")
                        response.raise_for_status()
                        return response.json()["pid"]
                    except httpx.TransportError:
                        return 0

                await _eventually(
                    health_pid, lambda pid: pid == process.pid, reason=f"{name} did not start",
                    timeout=90,
                )
                yield base_url, process

    @asynccontextmanager
    async def worker(
        self, api_url: str, name: str,
    ) -> AsyncIterator[tuple[asyncio.subprocess.Process, Path]]:
        health = self.directory / f"{name}.health"
        async with _process(
            "-m", "services.orchestration.control_plane_worker.main",
            env={
                **os.environ,
                "NO_PROXY": "127.0.0.1",
                "no_proxy": "127.0.0.1",
                "CONTROL_PLANE_BASE_URL": api_url,
                "CONTROL_PLANE_COMPANY_ID": COMPANY,
                "CONTROL_PLANE_WORKER_INTERNAL_KEY": INTERNAL_KEY,
                "CONTROL_PLANE_WORKER_OPERATOR_TOKEN": WORKER,
                "CONTROL_PLANE_WORKER_INTERVAL_SECONDS": "1",
                "CONTROL_PLANE_WORKER_TIMEOUT_SECONDS": "20",
                "CONTROL_PLANE_WORKER_HEALTH_FILE": str(health),
            },
            log_path=health.with_suffix(".log"),
        ) as process:
            yield process, health

    async def request(
        self, api_url: str, method: str, path: str, *, token: str = OPERATOR, **kwargs,
    ) -> httpx.Response:
        return await self.client.request(
            method, f"{api_url}{PREFIX}{path}", headers=_headers(token), **kwargs
        )

    async def get(self, api_url: str, path: str) -> dict:
        response = await self.request(api_url, "GET", path, params={"company_id": COMPANY})
        assert response.status_code == 200, response.text
        return response.json()

    async def seed(self, api_url: str, *, approval_required: bool) -> None:
        for path, body in (
            ("/companies", {"name": "Recurring worker fixture"}),
            ("/budgets/policies", {"scope": "company", "period": "total", "limit_usd": 1}),
            ("/agents", {
                "agent_id": ROLE,
                "display_name": "Recurring report publisher",
                "adapter_type": "http",
                "permissions": ["work.execute", "adapter:http", "tool:wakeup"],
                "escalation_policy": {"approval_required": approval_required},
                "adapter_config": {
                    "base_url": self.executor_url,
                    "contract_version": "1.0",
                    "heartbeat_enabled": True,
                    "heartbeat_interval_seconds": HEARTBEAT_SECONDS,
                    "max_cost_usd": CEILING,
                    "timeout_sec": 15,
                },
            }),
        ):
            response = await self.request(
                api_url, "POST", path, token=SETUP, json={"company_id": COMPANY, **body}
            )
            assert response.status_code == 201, response.text


@asynccontextmanager
async def _executor(directory: Path, release: asyncio.Event) -> AsyncIterator[str]:
    app = FastAPI()

    @app.post("/agent/request")
    async def publish_report(contract: ExecutorRequest, request: Request):
        assert request.headers["X-Internal-Key"] == INTERNAL_KEY
        assert request.headers["X-Executor-Contract"] == "1.0"
        assert request.headers["Idempotency-Key"] == contract.run_id
        assert contract.company_id == COMPANY and contract.agent_id == ROLE
        assert contract.action == "wakeup"
        assert contract.max_cost_usd == CEILING
        assert contract.work_item_id is None
        report = {"run_id": contract.run_id, "input": contract.input, "report": "Operating report"}
        with (directory / "reports.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(report) + "\n")
        await release.wait()
        return {
            "schema_version": "1.0",
            "status": "succeeded",
            "summary": report["report"],
            "cost_usd": COST,
        }

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Executor stopped before startup")
                    await asyncio.sleep(0.01)
            yield url
        finally:
            release.set()
            server.should_exit = True
            await asyncio.wait_for(task, 15)


@pytest.fixture
async def runtime(tmp_path: Path) -> AsyncIterator[Runtime]:
    raw_url = os.getenv("TEST_DATABASE_URL")
    if not raw_url:
        pytest.skip("TEST_DATABASE_URL must provide disposable PostgreSQL")
    url = make_url(raw_url)
    if not url.drivername.startswith("postgresql"):
        pytest.skip("TEST_DATABASE_URL must provide disposable PostgreSQL")
    url = url.set(drivername="postgresql+asyncpg")

    schema = f"test_recurring_worker_{uuid4().hex}"
    root_engine = create_async_engine(url)
    async with root_engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = root_engine.execution_options(schema_translate_map={None: schema})
    try:
        async with engine.begin() as connection:
            await connection.run_sync(control_plane_metadata.create_all)
        release = asyncio.Event()
        release.set()
        async with (
            _executor(tmp_path, release) as executor_url,
            httpx.AsyncClient(trust_env=False, timeout=5) as client,
        ):
            yield Runtime(
                tmp_path, url.render_as_string(hide_password=False), schema,
                async_sessionmaker(engine, expire_on_commit=False), executor_url, release, client,
            )
    finally:
        async with root_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await root_engine.dispose()


async def _read_list(runtime: Runtime, api_url: str, path: str, key: str) -> list[dict]:
    return (await runtime.get(api_url, path))[key]


async def _wait_for_wall_clock(timestamp: str) -> None:
    wait = (
        datetime.fromisoformat(timestamp) + timedelta(seconds=HEARTBEAT_SECONDS)
        - datetime.now(UTC)
    ).total_seconds()
    assert wait <= HEARTBEAT_SECONDS
    if wait > 0:
        await asyncio.sleep(wait)


async def _approve(runtime: Runtime, api_url: str, approval: dict) -> None:
    response = await runtime.request(
        api_url, "POST", f"/approvals/{approval['approval_id']}/approve",
        json={"reviewed_intent_hash": approval["metadata"]["execution_intent_hash"]},
    )
    assert response.status_code == 200, response.text


async def _scheduler_result(runtime: Runtime, api_url: str) -> dict:
    tick = await runtime.client.post(
        f"{api_url}{ENDPOINT}", headers=_headers(WORKER),
        json={"company_id": COMPANY, "limit": 500},
    )
    assert tick.status_code == 200, tick.text
    row, = tick.json()["results"]
    return row


@pytest.mark.asyncio
async def test_real_workers_preserve_heartbeat_approval_and_effect_across_restart(
    runtime: Runtime,
) -> None:
    async with runtime.api("first-api") as (api_url, first_api):
        await runtime.seed(api_url, approval_required=True)
        async with runtime.worker(api_url, "first-worker") as first_worker:
            await _wait_for_tick(*first_worker)
            approvals = await _read_list(runtime, api_url, "/approvals", "approvals")
            assert len(approvals) == 1
            first_approval = approvals[0]
            assert first_approval["status"] == "pending"
            assert first_approval["requested_by"] == WORKER_ACTOR
            assert not runtime.effects
            assert not await _read_list(runtime, api_url, "/budgets/usage", "usage")
            approval_id = first_approval["approval_id"]
            review_path = f"/approvals/{approval_id}/approve"
            missing = await runtime.request(api_url, "POST", review_path, json={})
            assert missing.status_code == 409, missing.text
            assert missing.json()["detail"] == "heartbeat_review_mismatch"
            await _wait_for_tick(*first_worker, after_ns=first_worker[1].stat().st_mtime_ns)
            assert await _read_list(runtime, api_url, "/approvals", "approvals") == [first_approval]
            assert not await _read_list(runtime, api_url, "/runs", "runs")
            assert not runtime.effects

            assert first_approval["company_id"] == COMPANY
            assert first_approval["source_agent_id"] == ROLE
            first_metadata = first_approval["metadata"]
            assert type(first_metadata["heartbeat_review_version"]) is int
            first_hash = first_metadata["execution_intent_hash"]
            assert re.fullmatch(r"[0-9a-f]{64}", first_hash)
            first_input = first_metadata["reviewed_parameters"]
            first_slot = datetime.fromisoformat(first_input["scheduled_at"])
            assert first_slot.timestamp() % HEARTBEAT_SECONDS == 0
            assert first_input == {
                "trigger": "heartbeat",
                "scheduled_at": first_slot.astimezone(UTC).isoformat(),
                "heartbeat_interval_seconds": HEARTBEAT_SECONDS,
            }
            assert first_metadata == {
                "execution_namespace": "scheduled_heartbeat",
                "heartbeat_review_version": 1,
                "reviewed_action": "wakeup",
                "reviewed_adapter_type": "http",
                "cost_ceiling_usd": f"{CEILING:.6f}",
                "execution_key": f"heartbeat:{ROLE}:{HEARTBEAT_SECONDS}:{int(first_slot.timestamp())}",
                "execution_intent_hash": first_hash,
                "reviewed_parameters": first_input,
            }

    await _wait_for_wall_clock(first_approval["created_at"])

    async with (
        runtime.api("restarted-api") as (api_url, api_process),
        runtime.api("contender-api") as (contender_url, contender_process),
        runtime.worker(api_url, "restarted-worker") as restarted,
        runtime.worker(contender_url, "contender-worker") as contender,
    ):
        assert len({first_api.pid, api_process.pid, contender_process.pid}) == 3
        assert len({first_worker[0].pid, restarted[0].pid, contender[0].pid}) == 3
        await asyncio.gather(_wait_for_tick(*restarted), _wait_for_tick(*contender))

        async def approvals() -> list[dict]:
            return await _read_list(runtime, api_url, "/approvals", "approvals")

        async def runs() -> list[dict]:
            return await _read_list(runtime, api_url, "/runs", "runs")

        pending_after_restart, = await approvals()
        assert pending_after_restart == first_approval
        assert not await runs()
        assert not runtime.effects

        denied = await runtime.request(
            contender_url, "POST", review_path, token=WORKER,
            json={"reviewed_intent_hash": first_hash},
        )
        assert denied.status_code == 403
        wrong_hash = ("1" if first_hash[0] == "0" else "0") + first_hash[1:]
        wrong = await runtime.request(
            api_url, "POST", review_path, json={"reviewed_intent_hash": wrong_hash}
        )
        assert wrong.status_code == 409, wrong.text
        assert wrong.json()["detail"] == "heartbeat_review_mismatch"
        await _wait_for_tick(*restarted, after_ns=restarted[1].stat().st_mtime_ns)
        assert await approvals() == [first_approval]
        assert not await runs()
        assert not runtime.effects

        await _approve(runtime, api_url, pending_after_restart)
        first_run, = await _eventually(
            runs, lambda rows: len(rows) == 1 and rows[0]["status"] == "succeeded",
            reason="Original reviewed heartbeat did not run after rollover",
        )
        assert runtime.effects == [
            {"run_id": first_run["run_id"], "input": first_input, "report": "Operating report"}
        ]
        assert first_run["work_item_id"] is None
        assert first_run["metadata"]["cost_is_estimate"] is False
        assert first_run["cost_usd"] == pytest.approx(COST)
        consumed, = await approvals()
        assert consumed["approval_id"] == approval_id and consumed["run_id"] == first_run["run_id"]
        assert consumed["status"] == "approved"
        assert consumed["resolved_by"] == OPERATOR_ACTOR
        assert consumed["metadata"]["execution_key"] == first_approval["metadata"]["execution_key"]
        assert consumed["metadata"]["reviewed_intent_hash"] == first_hash
        usage = await _read_list(runtime, api_url, "/budgets/usage", "usage")
        assert [(row["run_id"], row["cost_usd"]) for row in usage] == [(first_run["run_id"], COST)]
        assert usage[0]["metadata"]["execution_id"] == consumed["metadata"]["consumed_execution_id"]

        await _wait_for_wall_clock(first_run["completed_at"])
        all_approvals = await _eventually(
            approvals, lambda rows: len(rows) >= 2, reason="Later heartbeat did not request approval"
        )
        assert len(all_approvals) == 2
        later, = [row for row in all_approvals if row["approval_id"] != approval_id]
        assert later["status"] == "pending"
        assert later["metadata"]["execution_key"] != consumed["metadata"]["execution_key"]
        assert later["metadata"]["execution_intent_hash"] != first_hash
        assert "reviewed_intent_hash" not in later["metadata"]
        assert later["metadata"]["reviewed_parameters"]["scheduled_at"] > first_input["scheduled_at"]
        assert len(runtime.effects) == 1

        await _approve(runtime, api_url, later)
        all_runs = await _eventually(
            runs, lambda rows: len(rows) == 2 and all(row["status"] == "succeeded" for row in rows),
            reason="Approved later heartbeat did not complete",
        )
        assert len(runtime.effects) == 2
        assert {effect["run_id"] for effect in runtime.effects} == {row["run_id"] for row in all_runs}
        assert runtime.effects[1]["input"] == later["metadata"]["reviewed_parameters"]
        usage = await _read_list(runtime, api_url, "/budgets/usage", "usage")
        assert len(usage) == 2
        assert {row["run_id"] for row in usage} == {row["run_id"] for row in all_runs}
        assert sum(row["cost_usd"] for row in usage) == pytest.approx(2 * COST)


@pytest.mark.asyncio
async def test_real_workers_hold_effect_after_api_owner_death_for_operator_reconciliation(
    runtime: Runtime,
) -> None:
    runtime.release_response.clear()
    async with (
        runtime.api("owner-api") as (owner_url, owner),
        runtime.api("standby-api") as (standby_url, _),
    ):
        await runtime.seed(owner_url, approval_required=False)
        unresolved_path = "/executions/unresolved"
        async with runtime.worker(owner_url, "owner-worker"):
            async def reports() -> list[dict]:
                return runtime.effects

            effect, = await _eventually(
                reports, bool, reason="The HTTP executor did not publish its report"
            )
            run_id = effect["run_id"]
            before = await runtime.get(standby_url, f"/runs/{run_id}")
            assert before["status"] == "running"
            async with runtime.sessions() as session:
                lease = await session.scalar(
                    select(ExecutionLeaseTable).where(ExecutionLeaseTable.run_id == run_id)
                )
                assert lease is not None and lease.state == "running"
                reservation = await session.scalar(
                    select(ExecutionReservationTable).where(
                        ExecutionReservationTable.execution_id == lease.execution_id
                    )
                )
                assert reservation is not None and reservation.state == "reserved"
                assert float(reservation.amount_usd) == CEILING

            async with runtime.worker(standby_url, "standby-worker") as standby:
                await _wait_for_tick(*standby)
                running = await _scheduler_result(runtime, standby_url)
                assert (running["status"], running["skipped_reason"]) == (
                    "skipped", "already_running"
                ), running
                assert runtime.effects == [effect]
                owner.kill()
                assert await asyncio.wait_for(owner.wait(), 5) == -signal.SIGKILL
                runtime.release_response.set()
                still_running = await runtime.get(standby_url, f"/runs/{run_id}")
                assert still_running["status"] == "running"
                assert await runtime.get(standby_url, unresolved_path) == {
                    "items": [], "next_cursor": None
                }
                assert not await _read_list(runtime, standby_url, "/budgets/usage", "usage")
                body = {
                    "company_id": COMPANY,
                    "effects_reconciled": True,
                    "reason": "Inspected the persisted synthetic operating report",
                }
                path = f"/executions/{run_id}/recover"
                premature = await runtime.request(standby_url, "POST", path, json=body)
                assert premature.status_code == 409, premature.text

                # The killed process held a 1,000-second production lease. Simulate only
                # expiry of that lease after proving the real owner died and its effect exists.
                async with runtime.sessions.begin() as session:
                    expired = await session.execute(
                        update(ExecutionLeaseTable)
                        .where(ExecutionLeaseTable.run_id == run_id, ExecutionLeaseTable.state == "running")
                        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
                        .returning(ExecutionLeaseTable.run_id)
                    )
                    assert expired.scalar_one() == run_id

                async with (
                    runtime.api("replacement-api") as (replacement_url, replacement),
                    runtime.worker(replacement_url, "replacement-worker") as new_worker,
                ):
                    assert replacement.pid != owner.pid
                    await _wait_for_tick(*new_worker)
                    assert runtime.effects == [effect]
                    row = await _scheduler_result(runtime, replacement_url)
                    assert (row["status"], row["skipped_reason"], row["run_id"]) == (
                        "skipped", "execution_recovery_required", run_id
                    ), row
                    unresolved = await runtime.get(replacement_url, unresolved_path)
                    item, = unresolved["items"]
                    assert unresolved["next_cursor"] is None
                    assert item["run_id"] == run_id
                    assert item["resource_id"] == f"agent:{ROLE}"
                    assert item["agent_id"] == ROLE
                    assert item["state"] == "recovery_required"
                    assert item["expired"] is True

                    denied = await runtime.request(
                        replacement_url, "POST", path, token=WORKER, json=body
                    )
                    assert denied.status_code == 403
                    unreviewed = await runtime.request(
                        replacement_url, "POST", path, json={**body, "effects_reconciled": False}
                    )
                    assert unreviewed.status_code == 409, unreviewed.text
                    for field, value in (
                        ("effects_reconciled", "true"),
                        ("effects_reconciled", "yes"),
                        ("effects_reconciled", 1),
                        ("effects_reconciled", 1.0),
                        ("effects_reconciled", "false"),
                        ("effects_reconciled", 0),
                        ("effects_reconciled", None),
                        ("reason", " \t\n"),
                        ("reason", "\u00a0\u2003"),
                        ("reason", "\x1c"),
                    ):
                        refused = await runtime.request(
                            replacement_url, "POST", path, json={**body, field: value}
                        )
                        assert refused.status_code == 422, (field, value)

                    assert await runtime.get(replacement_url, unresolved_path) == unresolved
                    assert (await runtime.get(replacement_url, "/operating-metrics"))[
                        "unresolved_execution_leases"
                    ]["count"] == 1
                    assert (await runtime.get(replacement_url, f"/runs/{run_id}"))["status"] == "running"
                    assert not await _read_list(runtime, replacement_url, "/budgets/usage", "usage")
                    audits = await _read_list(runtime, replacement_url, "/audit-events", "audit_events")
                    assert not any(row["action"] == "execution.reconciled" for row in audits)
                    assert runtime.effects == [effect]

                    recovered = await runtime.request(replacement_url, "POST", path, json=body)
                    assert recovered.status_code == 200, recovered.text
                    assert recovered.json()["handoff"] == "operator_reviewed_retry"
                    await _wait_for_tick(*new_worker, after_ns=new_worker[1].stat().st_mtime_ns)
                    assert runtime.effects == [effect]
                    run, = await _read_list(runtime, replacement_url, "/runs", "runs")
                    assert run["run_id"] == run_id and run["status"] == "failed"
                    assert run["metadata"]["cost_is_estimate"] is True
                    assert run["cost_usd"] == pytest.approx(CEILING)
                    usage, = await _read_list(runtime, replacement_url, "/budgets/usage", "usage")
                    assert usage["run_id"] == run_id and usage["cost_usd"] == pytest.approx(CEILING)
                    assert usage["metadata"]["charged_ceiling"] is True
                    metrics = await runtime.get(replacement_url, "/operating-metrics")
                    assert metrics["unresolved_execution_leases"]["count"] == 0
                    assert await runtime.get(replacement_url, unresolved_path) == {
                        "items": [], "next_cursor": None
                    }
                    assert metrics["costs"]["charged_ceiling_usd_total"] == pytest.approx(CEILING)
                    audits = await _read_list(runtime, replacement_url, "/audit-events", "audit_events")
                    audit, = (row for row in audits if row["action"] == "execution.reconciled")
                    assert audit["actor_id"] == OPERATOR_ACTOR
                    assert audit["detail"]["run_id"] == run_id
                    assert audit["detail"]["reason"] == body["reason"]


@pytest.mark.asyncio
async def test_worker_lists_uncertain_http_effect_without_replaying_it(runtime: Runtime) -> None:
    runtime.release_response.clear()
    async with runtime.api("uncertain-api") as (url, _):
        await runtime.seed(url, approval_required=False)
        async with runtime.worker(url, "uncertain-worker"):
            async def unresolved() -> list[dict]:
                return await _read_list(runtime, url, "/executions/unresolved", "items")

            # The receiver writes the report but withholds its reply until the HTTP call times out.
            item, = await _eventually(unresolved, bool, timeout=40, reason="Missing uncertain HTTP run")
            runtime.release_response.set()
            effect, = runtime.effects
            assert item["run_id"] == effect["run_id"]
            assert item["state"] == "recovery_required"
            assert item["expired"] is True
            assert (await _scheduler_result(runtime, url))["skipped_reason"] == "execution_recovery_required"
            assert await unresolved() == [item]
            assert not await _read_list(runtime, url, "/budgets/usage", "usage")
            assert runtime.effects == [effect]


@pytest.mark.asyncio
async def test_real_api_preserves_outcome_review_and_closure_across_restarts(runtime: Runtime) -> None:
    from tests.control_plane.test_outcome_acceptance import _seed_reviewable, _versioned_output

    async with runtime.sessions.begin() as session:
        work, run, artifact = await _seed_reviewable(
            session,
            company_id=COMPANY,
            output=_versioned_output("process", response={"report": "Ready"}),
        )

    work_path = f"/work-items/{work.work_item_id}"
    review_path = f"{work_path}/accept"
    close_path = f"{work_path}/close"
    review_body = {"company_id": COMPANY, "artifact_id": artifact.artifact_id}
    rejected_reason = "The report needs a second review."
    accepted_reason_a = "The report meets the requirements."
    accepted_reason_b = "The source data confirms the report."
    close_body = {"company_id": COMPANY, "status": "completed", "reason": "Report accepted."}

    async def review(url: str, verdict: str, reason: str) -> dict:
        response = await runtime.request(
            url, "POST", review_path, token=REVIEWER,
            json={**review_body, "verdict": verdict, "reason": reason},
        )
        assert response.status_code == 200, response.text
        return response.json()["acceptance"]

    async def reject_stale_close(url: str, review_id: str, expected_work: dict) -> None:
        stale = await runtime.request(
            url, "POST", close_path, token=REVIEWER,
            json={**close_body, "expected_acceptance_id": review_id},
        )
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"] == "acceptance_changed"
        assert await runtime.get(url, work_path) == expected_work

    async with runtime.api("reject-api") as (api_url, reject_api):
        rejected = await review(api_url, "rejected", rejected_reason)
        rejection_id = rejected["acceptance_id"]

    async with runtime.api("accept-api") as (api_url, accept_api):
        blocked = await runtime.get(api_url, work_path)
        assert blocked["status"] == "blocked"
        assert blocked["metadata"]["last_outcome_review_id"] == rejection_id
        assert {"acceptance_id", "accepted_artifact_id"}.isdisjoint(blocked["metadata"])
        assert await review(api_url, "rejected", rejected_reason) == rejected
        denied = await runtime.request(api_url, "POST", close_path, token=REVIEWER, json=close_body)
        assert denied.status_code == 409, denied.text
        assert denied.json()["detail"] == "accepted_artifact_required"

        accepted_a = await review(api_url, "accepted", accepted_reason_a)
        acceptance_id_a = accepted_a["acceptance_id"]
        assert acceptance_id_a != rejection_id

    async with runtime.api("close-api") as (api_url, close_api):
        metadata = (await runtime.get(api_url, work_path))["metadata"]
        assert metadata["last_outcome_review_id"] == metadata["acceptance_id"] == acceptance_id_a
        assert metadata["accepted_artifact_id"] == artifact.artifact_id
        assert await review(api_url, "accepted", accepted_reason_a) == accepted_a

        accepted_b = await review(api_url, "accepted", accepted_reason_b)
        acceptance_id_b = accepted_b["acceptance_id"]
        assert acceptance_id_b not in {rejection_id, acceptance_id_a}
        before_close = await runtime.get(api_url, work_path)
        assert before_close["status"] == "blocked"
        metadata = before_close["metadata"]
        assert metadata["last_outcome_review_id"] == metadata["acceptance_id"] == acceptance_id_b
        assert metadata["accepted_artifact_id"] == artifact.artifact_id

        await reject_stale_close(api_url, acceptance_id_a, before_close)
        audits = await _read_list(runtime, api_url, "/audit-events", "audit_events")
        assert not any(row["detail"].get("command") == "close" for row in audits)

        current_close_body = {**close_body, "expected_acceptance_id": acceptance_id_b}
        closed = await runtime.request(
            api_url, "POST", close_path, token=REVIEWER, json=current_close_body,
        )
        assert closed.status_code == 200, closed.text
        completed = closed.json()
        assert completed["status"] == "completed"
        assert completed["metadata"]["acceptance_id"] == acceptance_id_b
        audits = await _read_list(runtime, api_url, "/audit-events", "audit_events")
        original_closure, = (row for row in audits if row["detail"].get("command") == "close")

    async with runtime.api("replay-close-api") as (api_url, replay_api):
        assert len({reject_api.pid, accept_api.pid, close_api.pid, replay_api.pid}) == 4
        persisted = await runtime.get(api_url, work_path)
        assert persisted == completed
        await reject_stale_close(api_url, acceptance_id_a, persisted)
        replay = await runtime.request(
            api_url, "POST", close_path, token=REVIEWER, json=current_close_body,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json() == persisted == await runtime.get(api_url, work_path)

        audits = await _read_list(runtime, api_url, "/audit-events", "audit_events")
        review_events = [row for row in audits if row["action"].startswith("outcome.")]
        review_actions = sorted(
            (row["action"], row["detail"]["acceptance_id"], row["detail"]["reason"])
            for row in review_events
        )
        assert review_actions == sorted([
            ("outcome.accepted", acceptance_id_a, accepted_reason_a),
            ("outcome.accepted", acceptance_id_b, accepted_reason_b),
            ("outcome.rejected", rejection_id, rejected_reason),
        ])
        for event in review_events:
            assert event["actor_id"] == REVIEWER_ACTOR and event["target_id"] == artifact.artifact_id
            assert event["run_id"] == run.run_id and event["detail"]["artifact_hash"] == artifact.content_hash
        closure, = (row for row in audits if row["detail"].get("command") == "close")
        assert closure == original_closure
        assert closure["actor_id"] == REVIEWER_ACTOR
        assert closure["detail"]["acceptance_id"] == acceptance_id_b
        assert closure["detail"]["reason"] == close_body["reason"]

    review_query = select(OutcomeAcceptanceTable).where(
        OutcomeAcceptanceTable.company_id == COMPANY,
        OutcomeAcceptanceTable.work_item_id == work.work_item_id,
    )
    async with runtime.sessions() as session:
        reviews = (await session.scalars(review_query)).all()
    assert {row.acceptance_id: (row.verdict, row.reason) for row in reviews} == {
        rejection_id: ("rejected", rejected_reason),
        acceptance_id_a: ("accepted", accepted_reason_a),
        acceptance_id_b: ("accepted", accepted_reason_b),
    }
    for row in reviews:
        assert row.actor_id == REVIEWER_ACTOR
        assert row.artifact_id == artifact.artifact_id
        assert row.run_id == run.run_id
        assert row.artifact_hash == artifact.content_hash
    assert not runtime.effects


def _serve_api(fd: int) -> None:
    # Each subprocess owns its own API connections. Pytest owns the fixture schema
    # so it survives even when an API process is killed without lifespan cleanup.
    settings.app_env = "test"
    settings.internal_service_key = INTERNAL_KEY
    settings.control_plane_company_id = COMPANY
    settings.control_plane_operators_json = _grants()
    settings.control_plane_http_adapter_allowlist = os.environ["RECURRING_FIXTURE_EXECUTOR_URL"]
    engine = create_async_engine(
        os.environ["RECURRING_FIXTURE_DATABASE_URL"],
        execution_options={"schema_translate_map": {None: os.environ["RECURRING_FIXTURE_SCHEMA"]}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(lifespan=lifespan)
    app.include_router(create_control_plane_router(session_provider=sessions))

    @app.get("/fixture-health")
    async def health():
        return {"pid": os.getpid()}

    with socket.socket(fileno=fd) as listener:
        uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[listener])


if __name__ == "__main__":
    _serve_api(int(sys.argv[1]))
