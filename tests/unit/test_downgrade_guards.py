"""Verify writer exclusion and offline output for guarded schema changes."""

from importlib import import_module
from io import StringIO

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError

_ONLINE = (
    "20261001_delivery_retention",
    "20261001_native_executor_receipts",
    "20261001_dev_qa_handoff",
    "20261002_dev_native_delivery",
)
_BUDGET = "20261226_budget_holds"
_SYNC = "20261225_sync_projection_target"
_TEMPLATE_NAMES = "20261230_control_plane_name_keys"


@pytest.mark.parametrize("revision", [*_ONLINE, _BUDGET])
def test_sqlite_excludes_competing_writes_before_the_first_check(tmp_path, revision):
    module = import_module(f"migrations.versions.{revision}")
    engine = create_engine(f"sqlite:///{tmp_path / 'ledger.db'}", connect_args={"timeout": 0})
    with engine.connect() as migration, engine.connect() as writer:
        with Operations.context(MigrationContext.configure(migration)):
            if "_dev_" in revision:
                migration.exec_driver_sql("CREATE TABLE dev_agent_tasks (id TEXT PRIMARY KEY, mr_iid INTEGER)")
            module.upgrade()
            migration.commit()
            checks = []

            @event.listens_for(migration, "before_cursor_execute")
            def check_lock(_connection, _cursor, statement, _parameters, _context, _executemany):
                if statement.lstrip().startswith("SELECT"):
                    with pytest.raises(OperationalError, match="database is locked"):
                        writer.exec_driver_sql("BEGIN IMMEDIATE")
                    writer.rollback()
                    checks.append(statement)

            module.downgrade()
            assert checks
    engine.dispose()


@pytest.mark.parametrize("revision", [*_ONLINE, _BUDGET, _SYNC, _TEMPLATE_NAMES])
def test_offline_downgrade_checks_data_or_stops_before_removal(revision):
    sql = StringIO()
    context = MigrationContext.configure(dialect_name="postgresql", opts={"as_sql": True, "output_buffer": sql})
    with Operations.context(context):
        module = import_module(f"migrations.versions.{revision}")
        if revision in _ONLINE:
            with pytest.raises(RuntimeError, match="online"):
                module.downgrade()
            assert not sql.getvalue()
            return
        module.downgrade()
    script = sql.getvalue()
    change = "TYPE VARCHAR(256)" if revision == _TEMPLATE_NAMES else "DROP "
    assert script.index("READ COMMITTED") < script.index("LOCK TABLE") < script.index(change)
    if revision == _TEMPLATE_NAMES:
        assert script.index("LOCK TABLE") < script.index("char_length(normalized_name) > 256") < script.index(change)
    assert "RAISE EXCEPTION" in script.split("LOCK TABLE", 1)[1]
    assert "%%" not in script
