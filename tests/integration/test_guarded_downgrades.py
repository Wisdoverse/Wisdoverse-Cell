"""Check guarded Alembic downgrades against concurrent PostgreSQL writers."""

import asyncio
import os
from collections.abc import AsyncIterator
from importlib import import_module
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, event, inspect, make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema, DropSchema

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

_BUDGET_REVISION = "20261226_budget_holds"
_BUDGET_TABLE = "control_plane_budget_holds"
_BUDGET_INSERT = (
    f"INSERT INTO {_BUDGET_TABLE} "
    "(attempt_id, company_id, budget_id, estimated_cost_usd, model, source_agent_id, state, created_at) "
    "VALUES ('hold', 'company', 'budget', 1, 'model', 'worker', 'open', now())"
)
_RETENTION_REVISION = "20261001_delivery_retention"
_RETENTION_TABLE = "control_plane_retention_runs"
_NATIVE_REVISION = "20261001_native_executor_receipts"
_NATIVE_TABLE = "qa_executor_requests"
_TEMPLATE_NAME_REVISION = "20261230_control_plane_name_keys"
_TEMPLATE_NAME_TABLE = "control_plane_company_template_names"
_TEMPLATE_NAME_INSERT = text(
    f"INSERT INTO {_TEMPLATE_NAME_TABLE} (normalized_name, company_id) VALUES (:name, :company_id)"
)
_TEMPLATE_NAME_BOUNDARY = "s" * 256


def _migrate(connection: Connection, revision: str, action: str) -> None:
    migration = import_module(f"migrations.versions.{revision}")
    with Operations.context(MigrationContext.configure(connection)):
        getattr(migration, action)()


@pytest_asyncio.fixture
async def migrated_engine(revision: str) -> AsyncIterator[AsyncEngine]:
    raw_url = os.getenv("TEST_DATABASE_URL")
    if not raw_url:
        pytest.skip("Set TEST_DATABASE_URL to an isolated PostgreSQL fixture.")
    url = make_url(raw_url)
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+asyncpg")
    if url.drivername != "postgresql+asyncpg":
        pytest.skip("TEST_DATABASE_URL must use PostgreSQL with asyncpg.")

    schema = f"test_guarded_downgrade_{uuid4().hex}"
    engine = create_async_engine(
        url,
        poolclass=NullPool,
        isolation_level="READ COMMITTED",
        connect_args={"server_settings": {"search_path": schema, "statement_timeout": "10000"}},
    )
    try:
        async with engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
        try:
            async with engine.begin() as connection:
                if revision != _NATIVE_REVISION:
                    await connection.run_sync(_migrate, "20260501_control_plane_ledger", "upgrade")
                if revision == _RETENTION_REVISION:
                    await connection.run_sync(_migrate, "20260502_reqmgr_tables", "upgrade")
                if revision == _TEMPLATE_NAME_REVISION:
                    await connection.run_sync(_migrate, "20261001_product_governance", "upgrade")
                    await connection.execute(
                        _TEMPLATE_NAME_INSERT, {"name": _TEMPLATE_NAME_BOUNDARY, "company_id": "existing"}
                    )
                await connection.run_sync(_migrate, revision, "upgrade")
                if revision == _BUDGET_REVISION:
                    await connection.exec_driver_sql(
                        "INSERT INTO control_plane_companies "
                        "(company_id, name, mission, metadata, created_at, updated_at) "
                        "VALUES ('company', 'Test Company', '', '{}', now(), now())"
                    )
                    await connection.exec_driver_sql(
                        "INSERT INTO control_plane_budget_policies "
                        "(budget_id, company_id, scope, period, limit_usd, warning_threshold, status, "
                        " model_allowlist, metadata, created_at, updated_at) "
                        "VALUES ('budget', 'company', 'company', 'monthly', 100, 0.8, 'active', "
                        "'[]', '{}', now(), now())"
                    )
            yield engine
        finally:
            async with engine.begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True))
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("revision", "table", "insert", "other_relations", "message"),
    [
        pytest.param(
            _BUDGET_REVISION,
            _BUDGET_TABLE,
            _BUDGET_INSERT,
            ("ix_budget_holds_open_policy", "ix_budget_holds_open_company"),
            "Cannot remove the populated budget hold ledger",
            id="budget-holds",
        ),
        pytest.param(
            _RETENTION_REVISION,
            _RETENTION_TABLE,
            f"INSERT INTO {_RETENTION_TABLE} "
            "(company_id, request_id, command_hash, receipt, created_at) "
            "VALUES ('company', 'request', 'hash', '{}', now())",
            (
                "requirement_delivery_handoffs",
                "control_plane_audit_retention_tombstones",
                "ix_control_artifact_audit_pins",
            ),
            "Delivery/retention downgrade requires empty durable receipt tables",
            id="delivery-retention",
        ),
        pytest.param(
            _NATIVE_REVISION,
            _NATIVE_TABLE,
            f"INSERT INTO {_NATIVE_TABLE} "
            "(run_id, company_id, request_hash, state, created_at, updated_at) "
            "VALUES ('run', 'company', 'hash', 'uncertain', now(), now())",
            (
                "requirement_manager_executor_requests",
                "pjm_executor_requests",
                "dev_agent_executor_requests",
            ),
            "Native executor ledger downgrade requires empty receipt tables",
            id="native-receipts",
        ),
    ],
)
@pytest.mark.parametrize("writer_commits", [True, False], ids=["commit", "rollback"])
async def test_downgrade_waits_for_pending_writer(
    migrated_engine, revision, table, insert, other_relations, message, writer_commits
):
    async with migrated_engine.connect() as migration, migrated_engine.connect() as writer:
        migration_pid = await migration.scalar(text("SELECT pg_backend_pid()"))
        if revision == _RETENTION_REVISION:
            await writer.exec_driver_sql(f"SELECT request_id FROM {table}")
        else:
            await writer.exec_driver_sql(insert)
        drops = []

        @event.listens_for(migration.sync_connection, "before_cursor_execute")
        def record_drop(_connection, _cursor, statement, _parameters, _context, _executemany):
            if statement.lstrip().upper().startswith("DROP "):
                drops.append(statement)

        async def downgrade() -> None:
            if writer_commits:
                with pytest.raises((RuntimeError, DBAPIError)) as refusal:
                    await migration.run_sync(_migrate, revision, "downgrade")
                error = refusal.value
                assert str(error.orig if isinstance(error, DBAPIError) else error).endswith(message)
                await migration.rollback()
            else:
                await migration.run_sync(_migrate, revision, "downgrade")
                await migration.commit()

        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            task = tasks.create_task(downgrade())
            while not await writer.scalar(
                text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": migration_pid}
            ):
                assert not task.done(), "Downgrade finished while the writer was pending."
            if revision == _RETENTION_REVISION:
                # Retention reads the run before writing tombstones in the same transaction.
                await writer.exec_driver_sql(
                    "INSERT INTO control_plane_audit_retention_tombstones "
                    "(audit_event_id, company_id, receipt, purged_at) VALUES ('event', 'company', '{}', now())"
                )
                await writer.exec_driver_sql(insert)
            if writer_commits:
                await writer.commit()
            else:
                await writer.rollback()
        if writer_commits:
            assert drops == []

    async with migrated_engine.connect() as reader:
        for relation in (table, *other_relations):
            exists = await reader.scalar(
                text("SELECT to_regclass(:relation) IS NOT NULL"), {"relation": relation}
            )
            assert exists is writer_commits, relation
        if writer_commits:
            assert await reader.scalar(text(f"SELECT COUNT(*) FROM {table}")) == 1
            if revision == _RETENTION_REVISION:
                assert await reader.scalar(text("SELECT COUNT(*) FROM control_plane_audit_retention_tombstones")) == 1


@pytest.mark.parametrize("revision", [_TEMPLATE_NAME_REVISION])
@pytest.mark.parametrize("writer_commits", [True, False], ids=["commit", "rollback"])
async def test_template_name_downgrade_waits_for_pending_key(migrated_engine, revision, writer_commits):
    expanded_name = ("ß" * 129).casefold()
    async with migrated_engine.connect() as migration, migrated_engine.connect() as writer:
        migration_pid = await migration.scalar(text("SELECT pg_backend_pid()"))
        await writer.execute(_TEMPLATE_NAME_INSERT, {"name": expanded_name, "company_id": "pending"})

        async def downgrade() -> None:
            if writer_commits:
                with pytest.raises(DBAPIError, match="Cannot narrow company template name keys"):
                    await migration.run_sync(_migrate, revision, "downgrade")
                await migration.rollback()
            else:
                await migration.run_sync(_migrate, revision, "downgrade")
                await migration.commit()

        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            task = tasks.create_task(downgrade())
            while not await writer.scalar(
                text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": migration_pid}
            ):
                assert not task.done(), "Downgrade finished while the template name was pending."
            if writer_commits:
                await writer.commit()
            else:
                await writer.rollback()

    def check_schema(connection: Connection) -> None:
        schema = inspect(connection)
        name = next(
            column for column in schema.get_columns(_TEMPLATE_NAME_TABLE)
            if column["name"] == "normalized_name"
        )
        assert name["type"].length == (None if writer_commits else 256)
        assert not name["nullable"]
        assert schema.get_pk_constraint(_TEMPLATE_NAME_TABLE)["constrained_columns"] == ["normalized_name"]
        assert any(
            constraint["column_names"] == ["company_id"]
            for constraint in schema.get_unique_constraints(_TEMPLATE_NAME_TABLE)
        )

    async with migrated_engine.connect() as reader:
        await reader.run_sync(check_schema)
        rows = await reader.execute(text(f"SELECT normalized_name, company_id FROM {_TEMPLATE_NAME_TABLE}"))
        expected = {(_TEMPLATE_NAME_BOUNDARY, "existing")}
        if writer_commits:
            expected.add((expanded_name, "pending"))
        assert {tuple(row) for row in rows} == expected


@pytest.mark.parametrize("revision", [_BUDGET_REVISION], ids=["budget-holds"])
@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "SERIALIZABLE"])
async def test_downgrade_rejects_stale_snapshot(migrated_engine, revision, isolation):
    count = text(f"SELECT COUNT(*) FROM {_BUDGET_TABLE}")
    async with migrated_engine.connect() as migration:
        await migration.execution_options(isolation_level=isolation)
        assert await migration.scalar(count) == 0
        async with migrated_engine.begin() as writer:
            await writer.exec_driver_sql(_BUDGET_INSERT)
        assert await migration.scalar(count) == 0
        with pytest.raises(DBAPIError, match="READ COMMITTED"):
            await migration.run_sync(_migrate, revision, "downgrade")
    async with migrated_engine.connect() as reader:
        assert await reader.scalar(count) == 1


@pytest.mark.parametrize("revision", [_NATIVE_REVISION, _RETENTION_REVISION])
async def test_downgrade_stays_in_current_schema(migrated_engine, revision):
    async with migrated_engine.connect() as migration:
        owner = await migration.scalar(text("SELECT current_schema()"))
        other = f"other_{uuid4().hex}"
        await migration.execute(CreateSchema(other))
        if revision == _NATIVE_REVISION:
            await migration.exec_driver_sql(f"SET LOCAL search_path TO {other}, {owner}")
            with pytest.raises(DBAPIError, match="current schema"):
                await migration.run_sync(_migrate, revision, "downgrade")
        else:
            await migration.exec_driver_sql(f"SET LOCAL search_path TO {owner}, {other}")
            await migration.exec_driver_sql("DROP INDEX ix_control_artifact_audit_pins")
            await migration.exec_driver_sql(f"CREATE TABLE {other}.artifacts (id int)")
            await migration.exec_driver_sql(
                f"CREATE INDEX ix_control_artifact_audit_pins ON {other}.artifacts (id)"
            )
            with pytest.raises(DBAPIError, match="does not exist"):
                await migration.run_sync(_migrate, revision, "downgrade")
