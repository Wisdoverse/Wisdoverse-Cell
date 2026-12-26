"""SQLite migration and schema smoke tests for the control-plane ledger."""

from datetime import datetime
from importlib import import_module
from unittest.mock import patch

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex

from shared.control_plane.tables import control_plane_metadata

_RUN_EVIDENCE_INDEXES = {
    "control_plane_approval_requests": "ix_control_approvals_run_id",
    "control_plane_budget_usage": "ix_control_budget_usage_run_id",
    "control_plane_audit_events": "ix_control_audit_run_id",
}


def _assert_sqlite_run_evidence_indexes(connection):
    inspector = inspect(connection)
    for table_name, index_name in _RUN_EVIDENCE_INDEXES.items():
        indexes = {index["name"]: index for index in inspector.get_indexes(table_name)}
        assert index_name in indexes
        index = indexes[index_name]
        assert index["column_names"] == ["run_id"]
        assert not index["unique"]
        predicate = index.get("dialect_options", {}).get("sqlite_where")
        assert str(predicate) == "run_id IS NOT NULL"


def test_control_plane_metadata_creates_partial_run_evidence_indexes():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        control_plane_metadata.create_all(connection)
        _assert_sqlite_run_evidence_indexes(connection)

    for table_name, index_name in _RUN_EVIDENCE_INDEXES.items():
        table = control_plane_metadata.tables[table_name]
        index = next(index for index in table.indexes if index.name == index_name)
        ddl = str(CreateIndex(index).compile(dialect=postgresql.dialect()))
        assert ddl.endswith("(run_id) WHERE run_id IS NOT NULL"), ddl


def test_run_evidence_index_migration_preserves_existing_indexes_and_rows():
    base_migration = import_module("migrations.versions.20260501_control_plane_ledger")
    engine = create_engine("sqlite:///:memory:")

    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys = ON")
        operations = Operations(MigrationContext.configure(connection))
        with patch.object(base_migration, "op", operations):
            base_migration.upgrade()

        tables = control_plane_metadata.tables
        connection.execute(
            tables["control_plane_companies"].insert(),
            {"company_id": "c1", "name": "Company"},
        )
        connection.execute(
            tables["control_plane_agent_runs"].insert(),
            {"run_id": "r1", "company_id": "c1", "agent_id": "agent"},
        )
        audit_events = tables["control_plane_audit_events"]
        connection.execute(
            audit_events.insert(),
            [
                {
                    "audit_event_id": event_id,
                    "run_id": run_id,
                    "company_id": "c1",
                    "action": "record",
                    "target_type": "company",
                    "target_id": "c1",
                }
                for event_id, run_id in (("a1", "r1"), ("a2", "r1"), ("a3", None))
            ],
        )
        audit_query = select(audit_events).order_by(audit_events.c.audit_event_id)
        audit_rows = connection.execute(audit_query).all()
        index_query = "SELECT name, sql FROM sqlite_schema WHERE type = 'index'"
        prior_indexes = dict(connection.exec_driver_sql(index_query).all())

        migration = import_module("migrations.versions.20261226_run_evidence_indexes")
        assert migration.down_revision == "20261225_sync_projection_target"
        with patch.object(migration, "op", operations):
            for apply, added_indexes in (
                (migration.upgrade, set(_RUN_EVIDENCE_INDEXES.values())),
                (migration.downgrade, set()),
                (migration.upgrade, set(_RUN_EVIDENCE_INDEXES.values())),
            ):
                apply()
                if added_indexes:
                    _assert_sqlite_run_evidence_indexes(connection)
                current_indexes = dict(connection.exec_driver_sql(index_query).all())
                assert current_indexes.keys() - prior_indexes.keys() == added_indexes
                assert {name: current_indexes[name] for name in prior_indexes} == prior_indexes
                assert connection.execute(audit_query).all() == audit_rows


def test_budget_holds_migration_preserves_ledger_and_matches_metadata():
    ledger_migration = import_module("migrations.versions.20260501_control_plane_ledger")
    parent_migration = import_module("migrations.versions.20261226_run_evidence_indexes")
    migration = import_module("migrations.versions.20261226_budget_holds")
    assert migration.down_revision == "20261226_run_evidence_indexes"
    engine = create_engine("sqlite:///:memory:")

    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys = ON")
        operations = Operations(MigrationContext.configure(connection))
        with patch.object(ledger_migration, "op", operations):
            ledger_migration.upgrade()
        with patch.object(parent_migration, "op", operations):
            parent_migration.upgrade()

        companies = control_plane_metadata.tables["control_plane_companies"]
        connection.execute(companies.insert(), {"company_id": "c1", "name": "Company"})
        company_rows = connection.execute(select(companies)).all()
        holds = control_plane_metadata.tables["control_plane_budget_holds"]

        for apply, table_exists in (
            (migration.upgrade, True),
            (migration.downgrade, False),
            (migration.upgrade, True),
        ):
            with patch.object(migration, "op", operations):
                apply()
            assert connection.execute(select(companies)).all() == company_rows
            assert (holds.name in inspect(connection).get_table_names()) is table_exists

        inspector = inspect(connection)
        columns = inspector.get_columns(holds.name)
        assert {column["name"] for column in columns} == {column.name for column in holds.columns}
        usage_column = next(column for column in columns if column["name"] == "usage_id")
        assert usage_column["nullable"]
        assert any(
            constraint["column_names"] == ["usage_id"]
            for constraint in inspector.get_unique_constraints(holds.name)
        ) or any(
            index["unique"] and index["column_names"] == ["usage_id"]
            for index in inspector.get_indexes(holds.name)
        )
        assert any(
            foreign_key["constrained_columns"] == ["usage_id"]
            and foreign_key["referred_table"] == "control_plane_budget_usage"
            for foreign_key in inspector.get_foreign_keys(holds.name)
        )

        policies = control_plane_metadata.tables["control_plane_budget_policies"]
        connection.execute(
            policies.insert(),
            {
                "budget_id": "b1",
                "company_id": "c1",
                "scope": "company",
                "period": "monthly",
                "limit_usd": 100,
                "created_at": datetime(2026, 1, 1),
                "updated_at": datetime(2026, 1, 1),
            },
        )
        connection.execute(
            holds.insert(),
            {
                "attempt_id": "h1",
                "company_id": "c1",
                "budget_id": "b1",
                "estimated_cost_usd": 1,
                "model": "model",
                "source_agent_id": "agent",
                "state": "open",
                "created_at": datetime(2026, 1, 1),
            },
        )
        hold_rows = connection.execute(select(holds)).all()
        with patch.object(migration, "op", operations), pytest.raises(
            RuntimeError, match="Cannot remove the populated budget hold ledger"
        ):
            migration.downgrade()
        assert connection.execute(select(holds)).all() == hold_rows
        assert connection.execute(select(companies)).all() == company_rows


def test_control_plane_migration_upgrades_clean_database():
    migration = import_module("migrations.versions.20260501_control_plane_ledger")
    engine = create_engine("sqlite:///:memory:")

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        operations = Operations(context)
        with patch.object(migration, "op", operations):
            migration.upgrade()

        tables = set(inspect(connection).get_table_names())

    assert {
        "control_plane_companies",
        "control_plane_goals",
        "control_plane_agent_roles",
        "control_plane_agent_runs",
        "control_plane_approval_requests",
        "control_plane_budget_usage",
        "control_plane_audit_events",
    }.issubset(tables)


def test_runtime_owned_table_migration_upgrades_clean_database():
    migration = import_module("migrations.versions.20260504_runtime_tables")
    engine = create_engine("sqlite:///:memory:")

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        operations = Operations(context)
        with patch.object(migration, "op", operations):
            migration.upgrade()

        tables = set(inspect(connection).get_table_names())

    assert {
        "pjm_agent_decomposition_records",
        "qa_acceptance_runs",
        "qa_acceptance_results",
        "dev_agent_tasks",
        "dev_agent_workflow_logs",
        "chat_agent_conversation_histories",
        "sync_agent_mappings",
        "analysis_agent_report_logs",
        "evolution_traces",
        "evolution_skill_configs",
        "evolution_experiments",
    }.issubset(tables)


def test_agent_prompt_config_migration_upgrades_clean_database():
    base_migration = import_module("migrations.versions.20260501_control_plane_ledger")
    migration = import_module("migrations.versions.20260505_agent_prompt_configs")
    engine = create_engine("sqlite:///:memory:")

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        operations = Operations(context)
        with patch.object(base_migration, "op", operations):
            base_migration.upgrade()
        with patch.object(migration, "op", operations):
            migration.upgrade()

        tables = set(inspect(connection).get_table_names())

    assert "control_plane_agent_prompt_configs" in tables
