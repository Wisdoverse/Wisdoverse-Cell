"""Measure the synthetic control-plane API over loopback HTTP."""

import argparse
import asyncio
import json
import os
import socket
import sys
from contextlib import redirect_stdout
from contextvars import ContextVar
from decimal import Decimal
from functools import partial
from time import perf_counter
from uuid import uuid4

import httpx
import uvicorn
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

os.environ.setdefault("PM_API_KEY", "synthetic-browser-api-key")

API = "/api/v1/control-plane"
AUTH = {
    "X-API-Key": os.environ["PM_API_KEY"],
    "X-Internal-Key": "synthetic-browser-internal",
    "X-Control-Plane-Operator-Token": "synthetic-browser-operator",
}


async def main(args):
    from scripts import roadmap_acceptance_server as fixture
    from shared.control_plane import work_item_execution_use_cases
    from shared.control_plane.run_evidence import hash_evidence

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
    operations = {}
    pool_peak = 0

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
        token = current.set(operations[key.decode()] if key else None)
        try:
            await fixture.app(scope, receive, send)
        finally:
            current.reset(token)

    if args.align_run_finalization:
        # Hold each measured Run at the same point after writes acquired FK locks.
        arrivals = asyncio.Barrier(args.concurrency)
        update_status = work_item_execution_use_cases.update_work_item_status_with_audit

        async def align_run_finalization(*args, **kwargs):
            scope = current.get()
            if scope is not None and scope["aligned"] and kwargs["status"] == "blocked":
                async with asyncio.timeout(15):
                    await arrivals.wait()
            return await update_status(*args, **kwargs)

        work_item_execution_use_cases.update_work_item_status_with_audit = align_run_finalization

    async def execute(client, index):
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
                "aligned": index >= 0 and name == "run",
            }
            operations[key] = row["operations"][name] = metrics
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
            item = await call(
                "create", "POST", "/work-items", status=201,
                json={"title": "Synthetic command measurement", "goal_id": "g_browser", "status": "ready"},
            )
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
            closed = await call("close", "POST", work + "/close", json={"status": "completed"})
            row["closed_ms"] = (perf_counter() - start) * 1000

            row.update(run_id=run_id, artifact_id=artifact_id)
            return row, (closed, artifact, receipt, reason)
        except Exception as exc:
            row["failure"] = f"{stage}: {type(exc).__name__}: {exc}"
            row["failure_ms"] = (perf_counter() - start) * 1000
            return row, None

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
        assert history["work_item"]["metadata"]["acceptance_id"] == acceptance["acceptance_id"]
        assert acceptance["actor_id"] == "browser-operator"
        assert closed["status"] == "completed"
        assert closed["company_id"] == fixture.COMPANY_ID
        assert closed["metadata"]["accepted_artifact_id"] == artifact_id
        assert len(runs) == 1 and runs[0]["run_id"] == run_id and runs[0]["status"] == "succeeded"
        assert runs[0]["cost_usd"] == Decimal("0.02")
        assert len(artifacts) == 1 and artifacts[0]["artifact_id"] == artifact_id
        assert artifact["run_id"] == run_id and artifact["work_item_id"] == work_id
        assert artifact["artifact_type"] == "run_walkthrough"
        assert artifact["content_hash"] == artifacts[0]["content_hash"] == acceptance["artifact_hash"]
        assert artifact["content_hash"] == hash_evidence(artifact["metadata"]["evidence"])
        assert len(charges) == 1 and charges[0]["cost_usd"] == Decimal("0.02")
        assert any(
            entry["type"] == "audit_event" and entry["data"]["action"] == "outcome.accepted"
            and entry["data"]["run_id"] == run_id
            and entry["data"]["detail"]["reason"] == reason
            and entry["data"]["detail"]["artifact_hash"] == artifact["content_hash"]
            for entry in history["activity"]
        )

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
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
                async with asyncio.timeout(10):
                    while fixture.engine.pool.checkedout():
                        await asyncio.sleep(0.01)
                pool_peak = 0
                attempts = []
                measurement_started = perf_counter()
                for start in range(0, args.samples, args.concurrency):
                    attempts.extend(await asyncio.gather(*(
                        execute(client, index)
                        for index in range(start, min(start + args.concurrency, args.samples))
                    )))
                result = {
                    "concurrency": args.concurrency,
                    "pool": args.pool,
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
    parser.add_argument("--align-run-finalization", action="store_true")
    args = parser.parse_args()
    if min(args.pool, args.concurrency, args.samples) < 1 or args.warmups < 0:
        parser.error("Use positive sample, pool, and concurrency counts and nonnegative warmups.")
    if args.align_run_finalization and args.samples % args.concurrency:
        parser.error("Aligned runs require a full concurrency group for each sample batch.")
    with redirect_stdout(sys.stderr):
        result = asyncio.run(main(args))
    print(json.dumps(result))
