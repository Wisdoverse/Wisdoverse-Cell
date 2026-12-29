"""Compare idle heartbeat scans with fresh and analyzed PostgreSQL tables."""

import argparse
import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager, redirect_stdout, suppress
from datetime import UTC, datetime, timedelta
from inspect import getfile
from pathlib import Path
from statistics import median
from time import perf_counter_ns
from uuid import uuid4

from sqlalchemy import event, insert, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

DRIVER = Path(__file__).resolve()
BASELINE_REVISION = "24083517fb468e2fede977c1384ebd0a5ada6f4f"
COMPANY = "cmp_idle_heartbeats"
CHECKED_AT = datetime(2026, 12, 1, tzinfo=UTC)
PAGE_SIZES = (10, 100, 500)
AGENT_IDS = tuple(f"enabled-{index:03d}" for index in range(max(PAGE_SIZES)))
WORKER_SAMPLE_TIMEOUT = 60
WORKER_SHUTDOWN_TIMEOUT = 5


class BenchmarkError(Exception):
    """Report a failure without including connection details."""


class IdleRunner:
    called = False

    async def wake(self, *_args, **_kwargs):
        self.called = True
        raise BenchmarkError("The idle scan attempted to wake a role.")


def git(checkout, *args):
    return subprocess.check_output(
        ("git", "--no-optional-locks", "-C", str(checkout), *args),
        text=True,
        stderr=subprocess.DEVNULL,
    ).strip()


def checkout_revisions(baseline, updated):
    revisions = {}
    for arm, checkout in (("baseline", baseline), ("updated", updated)):
        if Path(git(checkout, "rev-parse", "--show-toplevel")).resolve() != checkout:
            raise BenchmarkError(f"Use the root of the {arm} checkout.")
        if git(checkout, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
            raise BenchmarkError(f"Use a clean {arm} checkout.")
        revisions[f"{arm}_revision"] = git(checkout, "rev-parse", "HEAD")
    if revisions["baseline_revision"] != BASELINE_REVISION:
        raise BenchmarkError(f"Use baseline revision {BASELINE_REVISION}.")
    driver_path = DRIVER.relative_to(updated).as_posix()
    committed = git(
        updated, "ls-tree", "--object-only", revisions["updated_revision"], "--", driver_path
    )
    if not committed or committed != git(updated, "hash-object", driver_path):
        raise BenchmarkError("Commit the measurement driver in the updated checkout.")
    return revisions


@asynccontextmanager
async def checked_transaction(engine):
    async with engine.begin() as connection:
        if await connection.scalar(text("SELECT current_database()")) != engine.url.database:
            raise BenchmarkError("PostgreSQL connected to an unexpected database.")
        yield connection


@asynccontextmanager
async def seeded_schema(url, *, analyze):
    from shared.control_plane.execution_models import ExecutionLeaseTable
    from shared.control_plane.tables import (
        AgentRoleTable,
        AgentRunTable,
        CompanyContextTable,
        control_plane_metadata,
    )

    schema = f"measure_idle_heartbeats_{uuid4().hex}"
    measured_tables = [
        f'"{schema}"."{table.__tablename__}"'
        for table in (AgentRoleTable, AgentRunTable, ExecutionLeaseTable)
    ]
    engine = create_async_engine(url, hide_parameters=True)
    scoped = engine.execution_options(schema_translate_map={None: schema})
    try:
        async with checked_transaction(scoped) as connection:
            await connection.execute(CreateSchema(schema))
            await connection.run_sync(control_plane_metadata.create_all)
            for table in measured_tables:
                await connection.execute(text(f"ALTER TABLE {table} SET (autovacuum_enabled = false)"))
            await connection.execute(insert(CompanyContextTable.__table__).values(
                company_id=COMPANY, name="Idle heartbeat measurement"
            ))
            await connection.execute(insert(AgentRoleTable.__table__), [
                {
                    "role_id": f"role_{agent_id}",
                    "company_id": COMPANY,
                    "agent_id": agent_id,
                    "display_name": agent_id,
                    "status": "active",
                    "adapter_config": {
                        "heartbeat_enabled": True,
                        "heartbeat_interval_seconds": 60,
                    },
                    # Match the baseline's descending creation order to the agent ID order.
                    "created_at": CHECKED_AT - timedelta(seconds=index + 10),
                }
                for index, agent_id in enumerate(AGENT_IDS)
            ])
            await connection.execute(insert(AgentRunTable.__table__), [
                {
                    "run_id": f"run_{agent_id}",
                    "company_id": COMPANY,
                    "agent_id": agent_id,
                    "status": "succeeded",
                    "started_at": CHECKED_AT - timedelta(seconds=2),
                    "completed_at": CHECKED_AT - timedelta(seconds=1),
                }
                for agent_id in AGENT_IDS
            ])
            if analyze:
                await connection.execute(text(f"ANALYZE {', '.join(measured_tables)}"))
            version = await connection.scalar(text("SHOW server_version_num"))
        try:
            yield schema, version
        finally:
            async with checked_transaction(engine) as connection:
                await connection.execute(DropSchema(schema, cascade=True))
    finally:
        await engine.dispose()


async def measure(sessions, limit):
    from shared.control_plane.scheduler import AgentHeartbeatResult, ControlPlaneHeartbeatScheduler
    from shared.control_plane.store_factory import ControlPlaneStores

    statements = []

    def count_statements(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    runner = IdleRunner()
    async with sessions() as session:
        connection = await session.connection()
        await connection.execute(text("SET TRANSACTION READ ONLY"))
        store = ControlPlaneStores(session).agent_operations
        for cls in (ControlPlaneHeartbeatScheduler, type(store)):
            if not Path(getfile(cls)).resolve().is_relative_to(Path.cwd()):
                raise BenchmarkError("A worker imported code from another checkout.")
        scheduler = ControlPlaneHeartbeatScheduler(store, runner=runner)
        event.listen(connection.sync_connection, "before_cursor_execute", count_statements)
        started = perf_counter_ns()
        results = await scheduler.run_due_once(company_id=COMPANY, limit=limit, now=CHECKED_AT)
        elapsed_ns = perf_counter_ns() - started

    if runner.called or any(not sql.lstrip().startswith(("SELECT", "WITH")) for sql in statements):
        raise BenchmarkError("The idle scan attempted a wake or a non-read SQL statement.")
    if results != [
        AgentHeartbeatResult(COMPANY, agent_id, "skipped", skipped_reason="interval_not_elapsed")
        for agent_id in AGENT_IDS[:limit]
    ]:
        raise BenchmarkError("The idle scan returned unexpected results or order.")
    return {"elapsed_ns": elapsed_ns, "read_statements": len(statements)}


async def run_worker(schema, output, url):
    sys.path[0] = str(Path.cwd())
    engine = create_async_engine(
        url, pool_size=1, max_overflow=0, hide_parameters=True,
        execution_options={"schema_translate_map": {None: schema}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        while line := await asyncio.to_thread(sys.stdin.readline):
            result = await measure(sessions, int(line))
            print(json.dumps(result), file=output, flush=True)
    finally:
        await engine.dispose()


@asynccontextmanager
async def open_worker(checkout, schema):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-B", str(DRIVER), "--worker", schema,
        cwd=checkout, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        yield process
        await asyncio.wait_for(process.communicate(b""), WORKER_SHUTDOWN_TIMEOUT)
        if process.returncode:
            raise BenchmarkError("A measurement worker stopped unexpectedly.")
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()


async def sample(worker, arm, limit):
    try:
        async with asyncio.timeout(WORKER_SAMPLE_TIMEOUT):
            worker.stdin.write(f"{limit}\n".encode())
            await worker.stdin.drain()
            line = await worker.stdout.readline()
    except TimeoutError:
        raise BenchmarkError(f"The {arm} worker timed out at page {limit}.") from None
    if not line:
        raise BenchmarkError(f"The {arm} worker stopped before page {limit} completed.")
    result = json.loads(line)
    if "error" in result:
        raise BenchmarkError(f"The {arm} worker failed at page {limit}. {result['error']}")
    expected = limit + 1 if arm == "baseline" else 1
    observed = result["read_statements"]
    if observed != expected:
        raise BenchmarkError(f"The {arm} read count at page {limit} was {observed}. Expected {expected}.")
    return result


async def compare(baseline, updated, url, *, analyze):
    pages = []
    async with (
        seeded_schema(url, analyze=analyze) as (schema, version),
        open_worker(baseline, schema) as baseline_worker,
        open_worker(updated, schema) as updated_worker,
    ):
        workers = {"baseline": baseline_worker, "updated": updated_worker}
        for limit in PAGE_SIZES:
            warmup = {arm: await sample(worker, arm, limit) for arm, worker in workers.items()}
            pairs = []
            for order in (("baseline", "updated"), ("updated", "baseline")) * 4:
                pair = {arm: await sample(workers[arm], arm, limit) for arm in order}
                speedup = pair["baseline"]["elapsed_ns"] / pair["updated"]["elapsed_ns"]
                pairs.append({"order": order, **pair, "speedup": speedup})
            pages.append({
                "page_size": limit,
                "warmup": warmup,
                "pairs": pairs,
                "median_elapsed_ns": {
                    arm: median(pair[arm]["elapsed_ns"] for pair in pairs) for arm in workers
                },
                "median_speedup": median(pair["speedup"] for pair in pairs),
            })
    return {"postgresql_version_num": version, "pages": pages}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--baseline", type=Path, help=f"Trusted checkout of {BASELINE_REVISION}")
    mode.add_argument("--worker", help=argparse.SUPPRESS)
    args = parser.parse_args()
    output = sys.stdout
    updated = DRIVER.parents[1]
    sys.path.insert(0, str(updated))
    with redirect_stdout(sys.stderr):
        try:
            from scripts.migration_round_trip import parse_database_url

            try:
                url = parse_database_url(os.getenv("TEST_DATABASE_URL", ""))
            except ValueError:
                raise BenchmarkError(
                    "Set TEST_DATABASE_URL to one disposable asyncpg database ending in _test."
                ) from None
            if args.worker:
                asyncio.run(run_worker(args.worker, output, url))
                return 0
            baseline = args.baseline.resolve()
            before = checkout_revisions(baseline, updated)
            started_at = datetime.now(UTC)
            regimes = {
                regime: asyncio.run(compare(baseline, updated, url, analyze=regime == "analyzed"))
                for regime in ("fresh", "analyzed")
            }
            after = checkout_revisions(baseline, updated)
            if before != after:
                raise BenchmarkError("A checkout revision changed during measurement.")
            report = {
                **before,
                "started_at": started_at.isoformat(),
                "finished_at": datetime.now(UTC).isoformat(),
                "checked_at": CHECKED_AT.isoformat(),
                "regimes": regimes,
            }
            print(json.dumps(report), file=output)
            return 0
        except Exception as exc:
            message = str(exc) if isinstance(exc, BenchmarkError) else f"Benchmark failed ({type(exc).__name__})."
            if args.worker:
                print(json.dumps({"error": message}), file=output, flush=True)
            else:
                print(message, file=sys.stderr)
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
