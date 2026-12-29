"""SQLite migration and schema smoke tests for the control-plane ledger."""

from datetime import datetime
from importlib import import_module
from itertools import combinations, product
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


@pytest.fixture
def ledger_connection():
    ledger = import_module("migrations.versions.20260501_control_plane_ledger")
    tables = control_plane_metadata.tables
    with create_engine("sqlite://").connect() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys = ON")
        operations = Operations(MigrationContext.configure(connection))
        with patch.object(ledger, "op", operations):
            ledger.upgrade()
        connection.execute(
            tables["control_plane_companies"].insert(), {"company_id": "c1", "name": "Company"}
        )
        connection.execute(
            tables["control_plane_agent_runs"].insert(),
            {"run_id": "r1", "company_id": "c1", "agent_id": "agent"},
        )
        connection.execute(
            tables["control_plane_budget_policies"].insert(),
            {"budget_id": "b1", "company_id": "c1", "scope": "company", "period": "monthly", "limit_usd": 100},
        )
        connection.commit()
        yield connection


def _ledger_rows(connection):
    rows = {}
    for name in (
        "control_plane_companies",
        "control_plane_agent_runs",
        "control_plane_budget_policies",
        *_RUN_EVIDENCE_INDEXES,
    ):
        table = control_plane_metadata.tables[name]
        rows[name] = connection.execute(select(table).order_by(*table.primary_key.columns)).all()
    return rows


@pytest.mark.parametrize(
    ("linked_approvals", "linked_usage", "linked_audit"),
    [
        *product((False, True), repeat=3),
        pytest.param(None, None, True, id="audit-only-control"),
    ],
)
def test_run_evidence_index_migration_preserves_existing_indexes_and_rows(
    ledger_connection, linked_approvals, linked_usage, linked_audit
):
    connection = ledger_connection
    operations = Operations(MigrationContext.configure(connection))
    tables = control_plane_metadata.tables
    evidence_rows = (
        (
            "control_plane_approval_requests",
            linked_approvals,
            "p",
            {
                "category": "technical",
                "requested_by": "operator",
                "source_agent_id": "agent",
                "proposed_action": "Apply the change",
                "reason": "Check the migration",
                "risk": "Low",
                "rollback_note": "Revert the change",
            },
        ),
        (
            "control_plane_budget_usage",
            linked_usage,
            "u",
            {"budget_id": "b1", "cost_usd": 1, "model": "model"},
        ),
        (
            "control_plane_audit_events",
            linked_audit,
            "a",
            {"action": "record", "target_type": "company", "target_id": "c1"},
        ),
    )
    for table_name, linked, id_prefix, fields in evidence_rows:
        if linked is None:
            continue
        table = tables[table_name]
        primary_key = next(iter(table.primary_key.columns))
        run_ids = ("r1", "r1", None) if linked else (None, None, None)
        connection.execute(
            table.insert(),
            [
                {
                    primary_key.name: f"{id_prefix}{number}",
                    "company_id": "c1",
                    "run_id": run_id,
                    **fields,
                }
                for number, run_id in enumerate(run_ids, start=1)
            ],
        )

    connection.commit()
    ledger_rows = _ledger_rows(connection)
    index_query = "SELECT name, sql FROM sqlite_schema WHERE type = 'index'"
    prior_indexes = dict(connection.exec_driver_sql(index_query).all())
    evidence_indexes = {
        index_name: (
            f"CREATE INDEX {index_name} ON {table_name} (run_id) WHERE run_id IS NOT NULL"
        )
        for table_name, index_name in _RUN_EVIDENCE_INDEXES.items()
    }
    assert prior_indexes.keys().isdisjoint(evidence_indexes)

    migration = import_module("migrations.versions.20261226_run_evidence_indexes")
    assert migration.down_revision == "20261225_sync_projection_target"
    with patch.object(migration, "op", operations):
        for apply, added_indexes in (
            (migration.upgrade, evidence_indexes),
            (migration.downgrade, {}),
            (migration.upgrade, evidence_indexes),
        ):
            apply()
            current_indexes = dict(connection.exec_driver_sql(index_query).all())
            assert current_indexes == prior_indexes | added_indexes
            assert _ledger_rows(connection) == ledger_rows


@pytest.mark.parametrize(
    "states",
    [states for count in range(4) for states in combinations(("open", "charged", "released"), count)],
    ids=lambda states: "-".join(states) or "empty",
)
def test_budget_holds_migration_preserves_ledger_and_matches_metadata(ledger_connection, states):
    parent_migration = import_module("migrations.versions.20261226_run_evidence_indexes")
    migration = import_module("migrations.versions.20261226_budget_holds")
    assert migration.down_revision == "20261226_run_evidence_indexes"
    connection = ledger_connection
    operations = Operations(MigrationContext.configure(connection))
    with patch.object(parent_migration, "op", operations):
        parent_migration.upgrade()
    usage = control_plane_metadata.tables["control_plane_budget_usage"]
    holds = control_plane_metadata.tables["control_plane_budget_holds"]
    created_at = datetime(2026, 1, 1)
    terminal_at = datetime(2026, 1, 2)
    connection.execute(
        usage.insert(),
        {
            "usage_id": "u1",
            "company_id": "c1",
            "budget_id": "b1",
            "cost_usd": 1,
            "model": "model",
            "run_id": "r1",
            "created_at": terminal_at,
        },
    )
    ledger_rows = _ledger_rows(connection)
    connection.commit()

    for apply, table_exists in (
        (migration.upgrade, True),
        (migration.downgrade, False),
        (migration.upgrade, True),
    ):
        with patch.object(migration, "op", operations):
            apply()
        assert (holds.name in inspect(connection).get_table_names()) is table_exists
        assert _ledger_rows(connection) == ledger_rows
        _assert_sqlite_run_evidence_indexes(connection)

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

    hold_query = select(holds).order_by(holds.c.attempt_id)
    if not states:
        assert connection.execute(hold_query).all() == []
        return

    terminal_fields = {
        "open": {},
        "charged": {"usage_id": "u1", "terminal_at": terminal_at},
        "released": {
            "operator_id": "operator",
            "reason": "Provider confirmed no charge",
            "evidence_ref": "receipt-1",
            "terminal_at": terminal_at,
        },
    }
    for state in states:
        connection.execute(
            holds.insert(),
            {
                "attempt_id": f"hold-{state}",
                "company_id": "c1",
                "budget_id": "b1",
                "estimated_cost_usd": 1,
                "model": "model",
                "source_agent_id": "agent",
                "run_id": None if states == ("open",) else "r1",
                "state": state,
                "created_at": created_at,
                **terminal_fields[state],
            },
        )
    hold_rows = connection.execute(hold_query).all()
    assert {row.state for row in hold_rows} == set(states)
    connection.commit()

    with (
        pytest.raises(RuntimeError, match="Cannot remove the populated budget hold ledger"),
        patch.object(migration, "op", operations),
    ):
        migration.downgrade()
    # A rollback here would hide writes before the refusal.
    assert connection.execute(hold_query).all() == hold_rows
    assert _ledger_rows(connection) == ledger_rows
    _assert_sqlite_run_evidence_indexes(connection)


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
