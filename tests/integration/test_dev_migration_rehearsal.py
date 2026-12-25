"""Real PostgreSQL18 acceptance, fault recovery, drift rejection and isolation."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import create_async_engine

from agents.dev_agent.core.domain.native_delivery import NativeChild, NativeDispatch
from agents.dev_agent.core.domain.qa_handoff import DevQAHandoff
from scripts import dev_migration_rehearsal as rehearsal_module
from scripts.dev_migration_rehearsal import (
    SCHEMA_PREFIX,
    RehearsalFailure,
    candidate_config,
    checked_config,
    fresh_round_trip,
    inherited_fixture,
    parse_database_url,
    run_rehearsal,
    set_scope,
)
from shared.core.ids import generate_id, generate_ulid

pytestmark = [pytest.mark.integration, pytest.mark.requires_infra]
DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
CONTAINER = os.environ.get("POSTGRES_CONTAINER")


@pytest.fixture
async def database():
    if not DATABASE_URL:
        pytest.skip("Set TEST_DATABASE_URL for PostgreSQL18 migration acceptance")
    engine = create_async_engine(parse_database_url(DATABASE_URL))
    sentinel = "s41_public_test_" + uuid4().hex
    async with engine.begin() as connection:
        await connection.execute(
            text(f'CREATE TABLE public."{sentinel}" (id INTEGER PRIMARY KEY, value TEXT)')
        )
        await connection.execute(text(f"INSERT INTO public.\"{sentinel}\" VALUES (1, 'untouched')"))
    try:
        yield engine, sentinel
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f'DROP TABLE public."{sentinel}"'))
        await engine.dispose()


async def rehearsal_schemas(engine):
    async with engine.connect() as connection:
        return set(
            (
                await connection.execute(
                    text("SELECT nspname FROM pg_namespace WHERE starts_with(nspname, :prefix)"),
                    {"prefix": SCHEMA_PREFIX},
                )
            ).scalars()
        )


async def assert_public_sentinel(engine, sentinel):
    async with engine.connect() as connection:
        assert (
            await connection.scalar(text(f'SELECT value FROM public."{sentinel}" WHERE id = 1'))
            == "untouched"
        )


async def test_complete_postgresql_rehearsal_restores_after_loss_and_leaves_public_untouched(
    database,
):
    engine, sentinel = database
    before = await rehearsal_schemas(engine)
    result = await run_rehearsal(DATABASE_URL, container=CONTAINER)
    assert result["status"] == "passed"
    assert all(value == "passed" for value in result["checks"].values())
    assert {
        "backup_restore",
        "failure_atomicity",
        "schema_cleanup",
        "drift_rejected",
        "restored_tracking_round_trip",
    }.issubset(result["checks"])
    assert await rehearsal_schemas(engine) == before
    await assert_public_sentinel(engine, sentinel)
    assert DATABASE_URL not in json.dumps(result)


async def test_global_qa_handoff_downgrade_preserves_durable_project_and_receipt(database):
    engine, sentinel = database
    schema = SCHEMA_PREFIX + uuid4().hex
    config = Config()
    config.set_main_option("script_location", str(rehearsal_module.ROOT / "migrations"))
    script = ScriptDirectory.from_config(config)
    head = "20261001_dev_qa_handoff"
    previous = "20261001_delivery_retention"

    def downgrade(connection):
        context = MigrationContext.configure(connection, opts={
            "fn": lambda revisions, _: script._downgrade_revs(previous, revisions),
        })
        with Operations.context(context):
            context.run_migrations()

    binding = {"gitlab_project_id": 42, "mr_iid": 7, "head_sha": "a" * 40,
               "qa_trigger_event_id": generate_id("evt"), "runtime_target": "agents/dev_agent"}
    accepted = DevQAHandoff(
        workflow_id="rehearsal_fixture", wp_id=1, agent_name="dev-agent", **binding,
        accepted_result={
            "run_id": generate_ulid(), "gitlab_project_id": 42, "mr_iid": 7,
            "agent_name": "dev-agent", "commit_sha": binding["head_sha"], "verdict": "PASS",
            "source_evidence": {**binding, "scope": "runtime-python-l0", "files_checked": 1,
                                "report_sha256": "b" * 64, "manifest_sha256": "c" * 64},
        },
    )
    async with engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        await set_scope(connection, schema)
        await connection.run_sync(inherited_fixture)
        await connection.execute(text("UPDATE alembic_version SET version_num = :head"), {"head": head})
        await connection.execute(text("UPDATE dev_agent_tasks SET status = 'completed' WHERE id = 'task_probe'"))
        update_probe = text(
            "UPDATE dev_agent_tasks SET gitlab_project_id = :project, "
            "qa_handoff = CAST(:handoff AS JSONB) WHERE id = 'task_probe'"
        )
        select_probe = text("SELECT gitlab_project_id, qa_handoff FROM dev_agent_tasks WHERE id = 'task_probe'")
        index_exists = text("SELECT to_regclass('uq_dev_tasks_gitlab_mr') IS NOT NULL")
        for project, handoff in ((42, accepted.model_dump()), (42, None), (None, accepted.model_dump())):
            await connection.execute(update_probe, {"project": project, "handoff": json.dumps(handoff)})
            with pytest.raises(RuntimeError, match="requires empty durable project and handoff fields"):
                await connection.run_sync(downgrade)
            assert (await connection.execute(select_probe)).one() == (project, handoff)
            assert await connection.scalar(index_exists)
            assert await connection.scalar(text("SELECT version_num FROM alembic_version")) == head

        await connection.execute(update_probe, {"project": None, "handoff": "null"})
        await connection.run_sync(downgrade)
        assert not await connection.scalar(index_exists)
        assert await connection.scalar(text("SELECT version_num FROM alembic_version")) == previous
        assert await connection.scalar(text("SELECT COUNT(*) FROM dev_agent_tasks")) == 2
        await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await assert_public_sentinel(engine, sentinel)


@pytest.mark.parametrize(
    "phase",
    ["migration_checks", "backup", "destructive_loss", "restore", "restore_validation", "complete"],
)
async def test_orchestration_failures_clean_up_committed_schemas_and_preserve_other_runtime(
    database, phase
):
    engine, sentinel = database
    before = await rehearsal_schemas(engine)
    with pytest.raises(RehearsalFailure) as failed:
        await run_rehearsal(DATABASE_URL, container=CONTAINER, fail_at=phase)
    report = failed.value.report
    assert report["status"] == "failed"
    assert report["phase"] == phase
    assert report["checks"]["schema_cleanup"] == "passed"
    assert await rehearsal_schemas(engine) == before
    await assert_public_sentinel(engine, sentinel)


@pytest.mark.parametrize(
    "ddl",
    [
        "ALTER TABLE dev_agent_event_outbox ALTER COLUMN attempts SET DEFAULT 2",
        "ALTER TABLE dev_agent_event_outbox ALTER COLUMN event_type DROP NOT NULL",
        "ALTER TABLE dev_agent_tasks DROP CONSTRAINT ck_dev_status",
        "ALTER TABLE dev_agent_workflow_logs DROP CONSTRAINT dev_agent_workflow_logs_task_id_fkey",
    ],
)
async def test_actual_constraint_drift_is_rejected_before_stamp(database, ddl):
    engine, sentinel = database
    schema = SCHEMA_PREFIX + uuid4().hex
    async with engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        await set_scope(connection, schema)
        expected = await connection.run_sync(lambda conn: fresh_round_trip(conn, schema))
        await connection.run_sync(inherited_fixture)
        await connection.execute(text(ddl))
        with pytest.raises(RuntimeError, match="drift detected"):
            await connection.run_sync(
                lambda conn: command.stamp(checked_config(conn, expected, schema), "head")
            )
        assert not await connection.run_sync(
            lambda conn: inspect(conn).has_table("alembic_version_dev_agent")
        )
        assert (
            await connection.scalar(text("SELECT version_num FROM alembic_version"))
            == "legacy_head_sentinel"
        )
        await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await assert_public_sentinel(engine, sentinel)


async def test_candidate_refuses_public_schema_and_public_fallback(database):
    engine, sentinel = database
    schema = SCHEMA_PREFIX + uuid4().hex
    async with engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        await connection.execute(text("SET LOCAL search_path TO public"))
        with pytest.raises(RuntimeError, match="wrong schema"):
            await connection.run_sync(
                lambda conn: command.upgrade(candidate_config(conn, schema=schema), "head")
            )
        await connection.execute(
            text("SELECT set_config('search_path', :path, true)"), {"path": f"{schema}, public"}
        )
        with pytest.raises(RuntimeError, match="exclude other schemas"):
            await connection.run_sync(
                lambda conn: command.upgrade(candidate_config(conn, schema=schema), "head")
            )
        await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    await assert_public_sentinel(engine, sentinel)


async def test_concurrent_cli_runs_use_independent_schemas(database):
    engine, sentinel = database
    before = await rehearsal_schemas(engine)
    env = os.environ.copy()
    env.pop("REHEARSAL_REPORT", None)
    processes = [
        await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "scripts.dev_migration_rehearsal",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        for _ in range(2)
    ]
    try:
        outputs = await asyncio.wait_for(
            asyncio.gather(*(process.communicate() for process in processes)), timeout=40
        )
        for process, (stdout, stderr) in zip(processes, outputs, strict=True):
            assert process.returncode == 0, stderr.decode()
            assert json.loads(stdout)["status"] == "passed"
    finally:
        for process in processes:
            if process.returncode is None:
                process.kill()
                await process.wait()
    assert await rehearsal_schemas(engine) == before
    await assert_public_sentinel(engine, sentinel)


async def test_changed_source_invalidates_acceptance_and_cleans_up(database, monkeypatch):
    engine, sentinel = database
    before = await rehearsal_schemas(engine)
    original = rehearsal_module.source_identity
    calls = 0

    def changed_identity():
        nonlocal calls
        calls += 1
        identity = original()
        if calls > 1:
            identity["inputs_sha256"] = "changed-during-verification"
        return identity

    monkeypatch.setattr(rehearsal_module, "source_identity", changed_identity)
    with pytest.raises(RehearsalFailure) as failed:
        await run_rehearsal(DATABASE_URL, container=CONTAINER)
    assert failed.value.report["phase"] == "source_verification"
    assert failed.value.report["checks"]["schema_cleanup"] == "passed"
    assert await rehearsal_schemas(engine) == before
    await assert_public_sentinel(engine, sentinel)


async def test_corrupted_backup_restore_fails_closed_and_cleans_up(database, monkeypatch):
    engine, sentinel = database
    before = await rehearsal_schemas(engine)
    original = rehearsal_module.client_operation

    async def corrupted_restore(program, url, container, args, data=None):
        if program == "pg_restore":
            data = b"PGDMPinvalid-archive"
        return await original(program, url, container, args, data)

    monkeypatch.setattr(rehearsal_module, "client_operation", corrupted_restore)
    with pytest.raises(RehearsalFailure) as failed:
        await run_rehearsal(DATABASE_URL, container=CONTAINER)
    assert failed.value.report["phase"] == "restore"
    assert failed.value.report["checks"]["schema_cleanup"] == "passed"
    assert "invalid-archive" not in json.dumps(failed.value.report)
    assert await rehearsal_schemas(engine) == before
    await assert_public_sentinel(engine, sentinel)


async def test_restored_workflow_type_drift_fails_closed_and_cleans_up(database, monkeypatch):
    engine, sentinel = database
    before = await rehearsal_schemas(engine)
    original = rehearsal_module.client_operation
    schema = None
    changed = False
    marker = "synthetic-workflow-content"
    read_flag = text(
        "SELECT workflow_json #>> '{nodes,0,config,flag}' "
        "FROM dev_agent_workflow_logs WHERE id = 'log_probe'"
    )
    update_workflow = text(
        "UPDATE dev_agent_workflow_logs SET workflow_json = CAST(:workflow AS JSONB) "
        "WHERE id = 'log_probe' RETURNING workflow_json #>> '{nodes,0,config,flag}'"
    )

    def workflow(flag):
        return {"workflow": json.dumps({"nodes": [{"config": {"flag": flag, "label": marker}}]})}

    def seed_integer(connection):
        nonlocal schema
        inherited_fixture(connection)
        schema = connection.scalar(text("SELECT current_schema()"))
        assert connection.scalar(update_workflow, workflow(1)) == "1"

    async def restore_with_boolean(program, url, container, args, data=None):
        nonlocal changed
        output = await original(program, url, container, args, data)
        if program == "pg_restore":
            async with engine.begin() as connection:
                await set_scope(connection, schema)
                assert await connection.scalar(read_flag) == "1"
                assert await connection.scalar(update_workflow, workflow(True)) == "true"
            changed = True
        return output

    monkeypatch.setattr(rehearsal_module, "inherited_fixture", seed_integer)
    monkeypatch.setattr(rehearsal_module, "client_operation", restore_with_boolean)
    try:
        report = await run_rehearsal(DATABASE_URL, container=CONTAINER)
    except RehearsalFailure as failed:
        report = failed.report
    assert changed
    assert report["checks"]["schema_cleanup"] == "passed"
    assert await rehearsal_schemas(engine) == before
    await assert_public_sentinel(engine, sentinel)
    serialized = json.dumps(report)
    if DATABASE_URL in serialized:
        pytest.fail("The rehearsal report contains the database URL")
    assert marker not in serialized
    assert report["status"] == "failed"
    assert report["phase"] == "restore_validation"
    assert "backup_restore" not in report["checks"]


@pytest.mark.parametrize(
    ("table", "column", "row_id", "original", "changed"),
    [
        ("dev_agent_workflow_logs", "workflow_json", "log_probe", '{"flag": 1}', '{"flag": 1.0}'),
        ("dev_agent_tasks", "native_dispatch", "legacy_task", None, "null"),
    ],
    ids=["integer-to-decimal", "sql-null-to-json-null"],
)
async def test_snapshot_distinguishes_postgresql_values(database, table, column, row_id, original, changed):
    engine, _ = database
    schema = SCHEMA_PREFIX + uuid4().hex
    update = text(
        f"UPDATE {table} SET {column} = CAST(:value AS JSONB) "
        f"WHERE id = :id RETURNING CAST({column} AS TEXT)"
    )
    async with engine.connect() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        await set_scope(connection, schema)
        await connection.run_sync(lambda conn: rehearsal_module.rehearse(conn, schema))
        assert await connection.scalar(update, {"value": original, "id": row_id}) == original
        before = await connection.run_sync(rehearsal_module.snapshot)
        assert await connection.scalar(update, {"value": changed, "id": row_id}) == changed
        assert await connection.run_sync(rehearsal_module.snapshot) != before


async def test_inherited_fixture_covers_legacy_and_native_tasks(database):
    engine, _ = database
    schema = SCHEMA_PREFIX + uuid4().hex
    async with engine.connect() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        await set_scope(connection, schema)
        await connection.run_sync(inherited_fixture)
        legacy_is_null = text(
            "SELECT native_child IS NULL AND native_dispatch IS NULL "
            "FROM dev_agent_tasks WHERE id = 'legacy_task'"
        )
        assert await connection.scalar(legacy_is_null)
        task = await connection.execute(text(
            "SELECT wp_id, native_child, native_dispatch FROM dev_agent_tasks WHERE id = 'task_probe'"
        ))
        wp_id, raw_child, raw_dispatch = task.one()
        assert NativeChild.model_validate(raw_child).child_wp_id == wp_id
        NativeDispatch.model_validate(raw_dispatch)
