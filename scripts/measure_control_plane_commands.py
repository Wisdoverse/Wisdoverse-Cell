"""Measure the synthetic control-plane API over loopback HTTP."""

import argparse
import asyncio
import hashlib
import json
import os
import socket
import sys
from contextlib import ExitStack, contextmanager, redirect_stdout
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

import httpx
import uvicorn
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

API = "/api/v1/control-plane"
FIXTURE_COST_USD = Decimal("0.02")
AUTH = {
    "X-API-Key": "synthetic-browser-api-key",
    "X-Internal-Key": "synthetic-browser-internal",
    "X-Control-Plane-Operator-Token": "synthetic-browser-operator",
}


@dataclass
class RunAlignment:
    first_executor: asyncio.Event
    executors: asyncio.Barrier
    before_settlement: asyncio.Barrier


@contextmanager
def _loopback_listener():
    with socket.socket(proto=socket.IPPROTO_TCP) as listener:
        listener.bind(("127.0.0.1", 0))
        yield listener


async def main(args):
    driver_sha256 = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    os.environ["PM_API_KEY"] = AUTH["X-API-Key"]

    from scripts import roadmap_acceptance_server as fixture
    from shared.control_plane import work_item_execution_use_cases
    from shared.control_plane.agent_runner import ControlPlaneAgentRunner
    from shared.control_plane.run_evidence import hash_evidence
    from shared.control_plane.tables import AgentRunTable, BudgetUsageTable, WorkItemTable

    dependency_ids = [f"wi_dependency_{index:03d}" for index in range(args.dependencies, 0, -1)]
    create_request = {
        "title": "Synthetic command measurement",
        "goal_id": "g_browser",
        "status": "ready",
    }
    if dependency_ids:
        create_request["dependencies"] = dependency_ids

    await fixture.engine.dispose()
    fixture.engine = create_async_engine(
        fixture.DATABASE_URL,
        pool_size=args.pool,
        max_overflow=0,
        pool_timeout=args.pool_timeout,
        connect_args={"server_settings": {"search_path": fixture.schema}},
    )
    fixture.sessions = async_sessionmaker(fixture.engine, expire_on_commit=False)
    current = ContextVar("current_operation", default=None)
    current_alignment = ContextVar("current_run_alignment", default=None)
    operations = {}
    pool_peak = 0

    create_subprocess = asyncio.create_subprocess_exec

    async def observe_subprocess(*command, **kwargs):
        scope = current.get()
        tracked = scope is not None and "fixture_launch_calls" in scope
        if tracked:
            scope["fixture_launch_calls"] += 1
        process = await create_subprocess(*command, **kwargs)
        if tracked:
            scope["fixture_processes_started"] += 1
        return process

    @event.listens_for(fixture.engine.sync_engine, "checkout")
    def checkout(connection, record, proxy):
        nonlocal pool_peak
        pool_peak = max(pool_peak, fixture.engine.pool.checkedout())
        scope = current.get()
        record.info["operation"] = scope
        if scope:
            scope["checkouts"] += 1
            scope["held"] += 1
            scope["peak"] = max(scope["peak"], scope["held"])

    @event.listens_for(fixture.engine.sync_engine, "checkin")
    def checkin(connection, record):
        scope = record.info.pop("operation", None)
        if scope:
            scope["held"] -= 1

    @event.listens_for(fixture.engine.sync_engine, "before_cursor_execute")
    def cursor_execute(connection, cursor, statement, params, context, many):
        scope = current.get()
        if scope:
            scope["statements"] += 1

    def transaction_event(name, connection):
        scope = current.get()
        if scope:
            scope[name] += 1

    for name in ("begin", "commit", "rollback"):
        event.listen(fixture.engine.sync_engine, name, partial(transaction_event, name))

    async def app(scope, receive, send):
        headers = dict(scope.get("headers", []))
        key = headers.get(b"x-synthetic-operation")
        metrics, alignment = operations[key.decode()] if key else (None, None)
        token = current.set(metrics)
        alignment_token = current_alignment.set(alignment)
        try:
            await fixture.app(scope, receive, send)
        finally:
            current_alignment.reset(alignment_token)
            current.reset(token)

    execute_adapter = ControlPlaneAgentRunner._execute_adapter
    update_status = work_item_execution_use_cases.update_work_item_status_with_audit

    async def align_executor(runner, *args, **kwargs):
        alignment = current_alignment.get()
        if alignment is not None:
            # The runner has committed its claim and released its transaction.
            scope = current.get()
            scope["held_at_executor"] = scope["held"]
            alignment.first_executor.set()
            async with asyncio.timeout(15):
                await alignment.executors.wait()
        output = await execute_adapter(runner, *args, **kwargs)
        if alignment is not None:
            # Wait before any settlement can lock the company.
            async with asyncio.timeout(15):
                await alignment.before_settlement.wait()
        return output

    async def observe_run_finalization(*args, **kwargs):
        alignment = current_alignment.get()
        if alignment is not None and kwargs["status"] == "blocked":
            scope = current.get()
            scope["held_at_finalizer"] = scope["held"]
        return await update_status(*args, **kwargs)

    async def execute(client, index, *, alignment=None, wait_for_leader=False):
        start = perf_counter()
        row = {"index": index, "operations": {}}
        stage = "create"
        identity = uuid4().hex

        async def call(name, method, path, *, status=200, **kwargs):
            nonlocal stage
            stage = name
            key = f"{index}.{name}"
            metrics = {
                "statements": 0, "checkouts": 0, "peak": 0, "held": 0,
                "begin": 0, "commit": 0, "rollback": 0,
                "aligned": alignment is not None and name == "run",
            }
            if name == "run":
                metrics.update(fixture_launch_calls=0, fixture_processes_started=0)
            row["operations"][name] = metrics
            operations[key] = (metrics, alignment if name == "run" else None)
            started = perf_counter()
            try:
                response = await client.request(
                    method, API + path, headers={"X-Synthetic-Operation": key}, **kwargs
                )
                if response.status_code != status:
                    raise RuntimeError(f"HTTP {response.status_code}: {response.text[:200]}")
                return response.json(parse_float=Decimal)
            finally:
                metrics["milliseconds"] = (perf_counter() - started) * 1000

        try:
            if alignment is not None and wait_for_leader:
                async with asyncio.timeout(15):
                    await alignment.first_executor.wait()
            item = await call(
                "create", "POST", "/work-items", status=201,
                json=create_request,
            )
            assert item["dependencies"] == dependency_ids
            work_id = row["work_item_id"] = item["work_item_id"]
            work = f"/work-items/{work_id}"
            await call(
                "reassign", "POST", work + "/reassign", json={"owner_agent_id": "dev-browser"}
            )
            execution = await call(
                "run", "POST", work + "/run", json={"idempotency_key": identity}
            )
            run_id, artifact_id = execution["run"]["run_id"], execution["evidence_artifact_id"]
            artifact = await call("artifact", "GET", f"/artifacts/{artifact_id}")
            reason = "Verified the synthetic measurement evidence."
            receipt = await call(
                "accept", "POST", work + "/accept",
                json={"artifact_id": artifact_id, "verdict": "accepted", "reason": reason},
            )
            row["accepted_ms"] = (perf_counter() - start) * 1000
            closed = await call(
                "close", "POST", work + "/close",
                json={
                    "status": "completed",
                    "expected_acceptance_id": receipt["acceptance"]["acceptance_id"],
                },
            )
            row["closed_ms"] = (perf_counter() - start) * 1000

            row.update(run_id=run_id, artifact_id=artifact_id)
            return row, (closed, artifact, receipt, reason)
        except Exception as exc:
            row["failure"] = f"{stage}: {type(exc).__name__}: {exc}"
            row["failure_ms"] = (perf_counter() - start) * 1000
            return row, None
        finally:
            if alignment is not None and not wait_for_leader:
                alignment.first_executor.set()

    async def verify_workflow(client, row, evidence):
        async def fetch(path, **params):
            response = await client.get(API + path, params=params)
            response.raise_for_status()
            return response.json(parse_float=Decimal)

        closed, artifact, receipt, reason = evidence
        work_id, run_id, artifact_id = row["work_item_id"], row["run_id"], row["artifact_id"]
        runs = (await fetch("/runs", work_item_id=work_id))["runs"]
        artifacts = (await fetch("/artifacts", work_item_id=work_id, run_id=run_id))["artifacts"]
        charges = (await fetch("/budgets/usage", run_id=run_id))["usage"]
        history = await fetch(f"/work-items/{work_id}/activity")
        acceptance = receipt["acceptance"]
        assert history["work_item"]["status"] == "completed"
        assert history["work_item"]["dependencies"] == dependency_ids
        assert history["work_item"]["metadata"]["acceptance_id"] == acceptance["acceptance_id"]
        assert acceptance["actor_id"] == "browser-operator"
        assert closed["status"] == "completed"
        assert closed["company_id"] == fixture.COMPANY_ID
        assert closed["metadata"]["accepted_artifact_id"] == artifact_id
        assert closed["metadata"]["acceptance_id"] == acceptance["acceptance_id"]
        assert len(runs) == 1 and runs[0]["run_id"] == run_id and runs[0]["status"] == "succeeded"
        assert runs[0]["cost_usd"] == FIXTURE_COST_USD
        assert len(artifacts) == 1 and artifacts[0]["artifact_id"] == artifact_id
        assert artifact["run_id"] == run_id and artifact["work_item_id"] == work_id
        assert artifact["artifact_type"] == "run_walkthrough"
        assert artifact["content_hash"] == artifacts[0]["content_hash"] == acceptance["artifact_hash"]
        assert artifact["content_hash"] == hash_evidence(artifact["metadata"]["evidence"])
        assert len(charges) == 1 and charges[0]["cost_usd"] == FIXTURE_COST_USD
        assert row["operations"]["run"]["fixture_processes_started"] == 1
        assert any(
            entry["type"] == "audit_event" and entry["data"]["action"] == "outcome.accepted"
            and entry["data"]["run_id"] == run_id
            and entry["data"]["detail"]["reason"] == reason
            and entry["data"]["detail"]["artifact_hash"] == artifact["content_hash"]
            for entry in history["activity"]
        )

    async def measure_cost(attempts, prior_usage_ids):
        async with fixture.sessions() as session:
            rows = await session.execute(
                select(BudgetUsageTable, AgentRunTable.work_item_id)
                .outerjoin(AgentRunTable, AgentRunTable.run_id == BudgetUsageTable.run_id)
                .where(BudgetUsageTable.company_id == fixture.COMPANY_ID)
            )
            usage = [(charge, work_id) for charge, work_id in rows if charge.usage_id not in prior_usage_ids]

        verified = [row for row in attempts if "failure" not in row]
        verified_items = {row["work_item_id"] for row in verified}
        measured_items = {row["work_item_id"] for row in attempts if "work_item_id" in row}
        assert all(work_id in measured_items for _, work_id in usage)
        failed_usage = [charge for charge, work_id in usage if work_id not in verified_items]

        def money(charges):
            return sum((Decimal(str(charge.cost_usd)) for charge in charges), Decimal(0))

        def processes(rows, metric):
            return sum(row["operations"].get("run", {}).get(metric, 0) for row in rows)

        launches = processes(attempts, "fixture_processes_started")
        failed_launches = launches - processes(verified, "fixture_processes_started")
        nominal = FIXTURE_COST_USD * launches
        recorded = money(charge for charge, _ in usage)
        return {
            "verified_outcomes": len(verified),
            "budget_charge_rows": len(usage),
            "failed_attempt_budget_charge_rows": len(failed_usage),
            "recorded_budget_usd": str(recorded),
            "failed_attempt_budget_usd": str(money(failed_usage)),
            "recorded_budget_usd_per_verified_outcome": f"{recorded / len(verified):.4f}" if verified else None,
            "fixture_launch_calls": processes(attempts, "fixture_launch_calls"),
            "fixture_processes_started": launches,
            "failed_attempt_processes_started": failed_launches,
            "fixture_processes_per_verified_outcome": round(launches / len(verified), 4) if verified else None,
            "fixture_nominal_usd": str(nominal),
            "failed_attempt_fixture_nominal_usd": str(FIXTURE_COST_USD * failed_launches),
            "fixture_nominal_usd_per_verified_outcome": f"{nominal / len(verified):.4f}" if verified else None,
            "recorded_input_tokens": sum(charge.input_tokens for charge, _ in usage),
            "recorded_output_tokens": sum(charge.output_tokens for charge, _ in usage),
        }

    with ExitStack() as patches, _loopback_listener() as listener:
        patches.enter_context(patch.object(asyncio, "create_subprocess_exec", observe_subprocess))
        if args.align_run_finalization:
            patches.enter_context(patch.object(ControlPlaneAgentRunner, "_execute_adapter", align_executor))
            patches.enter_context(patch.object(
                work_item_execution_use_cases, "update_work_item_status_with_audit", observe_run_finalization
            ))
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("The synthetic API did not start.")
                await asyncio.sleep(0.01)
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{listener.getsockname()[1]}",
                headers=AUTH, trust_env=False, timeout=30,
            ) as client:
                (await client.get("/health")).raise_for_status()
                if dependency_ids:
                    async with fixture.sessions.begin() as session:
                        session.add_all(
                            WorkItemTable(
                                work_item_id=dependency_id,
                                company_id=fixture.COMPANY_ID,
                                title="Synthetic dependency",
                                status="completed",
                            )
                            for dependency_id in dependency_ids
                        )
                warmup_failures = []
                for index in range(args.warmups):
                    warmup, evidence = await execute(client, index - args.warmups)
                    if evidence is not None:
                        try:
                            await verify_workflow(client, warmup, evidence)
                        except Exception as exc:
                            warmup["failure"] = f"verify: {type(exc).__name__}: {exc}"
                    if "failure" in warmup:
                        warmup_failures.append(warmup["failure"])
                async with fixture.sessions() as session:
                    prior_usage_ids = set(await session.scalars(select(BudgetUsageTable.usage_id)))
                async with asyncio.timeout(10):
                    while fixture.engine.pool.checkedout():
                        await asyncio.sleep(0.01)
                pool_peak = 0
                attempts = []
                measurement_started = perf_counter()
                for start in range(0, args.samples, args.concurrency):
                    batch = range(start, min(start + args.concurrency, args.samples))
                    alignment = None
                    if args.align_run_finalization and len(batch) == args.concurrency > 1:
                        alignment = RunAlignment(
                            asyncio.Event(), asyncio.Barrier(len(batch)), asyncio.Barrier(len(batch))
                        )
                    attempts.extend(await asyncio.gather(*(
                        execute(client, index, alignment=alignment, wait_for_leader=index != start)
                        for index in batch
                    )))
                result = {
                    "concurrency": args.concurrency,
                    "dependencies": args.dependencies,
                    "pool": args.pool,
                    "pool_timeout": args.pool_timeout,
                    "driver_sha256": driver_sha256,
                    "pool_peak": pool_peak,
                    "elapsed_ms": (perf_counter() - measurement_started) * 1000,
                    "warmups": args.warmups,
                    "warmup_failures": warmup_failures,
                    "aligned_run_finalization": args.align_run_finalization,
                    "attempts": [row for row, _ in attempts],
                }
                for row, evidence in attempts:
                    if evidence is not None:
                        try:
                            await verify_workflow(client, row, evidence)
                        except Exception as exc:
                            row["failure"] = f"verify: {type(exc).__name__}: {exc}"
                for key in ("run_id", "artifact_id"):
                    values = [row[key] for row, _ in attempts if key in row]
                    assert len(values) == len(set(values)), key
                result["cost"] = await measure_cost(result["attempts"], prior_usage_ids)
        finally:
            server.should_exit = True
            await task
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--pool", type=int, default=8)
    parser.add_argument("--pool-timeout", type=float, default=3)
    parser.add_argument("--samples", type=int, default=8)
    parser.add_argument("--warmups", type=int, default=1)
    parser.add_argument("--dependencies", type=int, default=0, metavar="N",
                        help="Set the number of completed dependencies per work item (0 to 100).")
    parser.add_argument("--align-run-finalization", action="store_true")
    args = parser.parse_args()
    if min(args.pool, args.concurrency, args.samples) < 1 or args.warmups < 0:
        parser.error("Use positive sample, pool, and concurrency counts and nonnegative warmups.")
    if not 0 <= args.dependencies <= 100:
        parser.error("--dependencies must be between 0 and 100.")
    with redirect_stdout(sys.stderr):
        result = asyncio.run(main(args))
    print(json.dumps(result))
