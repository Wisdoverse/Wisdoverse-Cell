"""Check migration target selection and failure reporting without connecting."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine, text

from scripts import migration_round_trip as runner

_TARGET = "postgresql+asyncpg://op%40team:encoded%40pw%2F%25@db.example/receipts_test"


def test_migration_target_decodes_credentials_and_pins_the_port(monkeypatch):
    monkeypatch.setenv("PGPORT", "1")
    url = runner.parse_database_url(_TARGET)
    assert (url.username, url.password, url.host, url.port, url.database) == (
        "op@team", "encoded@pw/%", "db.example", 5432, "receipts_test",
    )
    local = runner.parse_database_url(None)
    assert (local.host, local.port, local.database) == ("127.0.0.1", 5433, "wisdoverse_cell_migration_test")
    ipv6 = runner.parse_database_url("postgresql+asyncpg://op@[::1]:5433/receipts_test")
    assert (ipv6.host, ipv6.port) == ("::1", 5433)


@pytest.mark.parametrize("target", [
    "", "postgresql://op@db/receipts_test", "postgresql+asyncpg://host/db_test",
    "postgresql+asyncpg://op:bad%00pw@db/receipts_test",
    "postgresql+asyncpg://%ff@db/receipts_test",
    *[
        f"postgresql+asyncpg://{credentials}@{part}"
        for credentials in ("op", "op:private")
        for part in (
            "db/prod", "db/test", "db/receipts_test?", "db/receipts_test?host=other",
            "db/receipts_test#other", "host/other@db/receipts_test", "db,other/receipts_test",
            "db:0/receipts_test", "db:65536/receipts_test", "db/" + "a" * 59 + "_test",
            "[invalid]/receipts_test", "[::1:2:3:4:5:6:7:8]/receipts_test",
        )
    ],
])
async def test_migration_rejects_ambiguous_targets_before_connecting(target, monkeypatch, capsys):
    monkeypatch.setenv("TEST_DATABASE_URL", target)
    create = MagicMock()
    monkeypatch.setattr(runner, "create_async_engine", create)
    assert await runner.main() == 1
    create.assert_not_called()
    out, err = capsys.readouterr()
    output = out + err
    assert not target or target not in output
    assert "private" not in output


def test_alembic_refuses_to_commit_a_callers_open_transaction(monkeypatch):
    monkeypatch.setattr("logging.config.fileConfig", lambda *_: None)
    monkeypatch.setattr(
        "sqlalchemy.ext.asyncio.async_engine_from_config",
        lambda *args, **kwargs: pytest.fail("Alembic opened a second connection"),
    )
    with create_engine("sqlite://").connect() as connection:
        connection.execute(text("CREATE TABLE fixture (value INTEGER)"))
        connection.commit()
        connection.execute(text("INSERT INTO fixture VALUES (7)"))
        with pytest.raises(RuntimeError, match="idle connection"):
            runner._run_migration(connection, runner.command.upgrade, "head")
        assert connection.in_transaction()
        connection.rollback()
        assert connection.scalar(text("SELECT count(*) FROM fixture")) == 0


@pytest.mark.parametrize("failure,expected", [
    ("database", 1), ("schema", 1), ("upgrade", 1), ("downgrade", 2),
    ("re-upgrade", 3), ("probe", 4), ("defaults", 4), (None, 0),
])
async def test_migration_stages_share_one_target(failure, expected, monkeypatch, capsys):
    monkeypatch.setenv("TEST_DATABASE_URL", _TARGET)
    monkeypatch.setenv("POSTGRES_DB", "unrelated")
    monkeypatch.setenv("DATABASE_URL", "unrelated")
    create = MagicMock()
    engine = create.return_value
    engine.dispose = AsyncMock()
    connection = MagicMock()
    engine.connect.return_value.__aenter__.return_value = connection
    connection.rollback = AsyncMock()
    probe = connection.begin.return_value.__aenter__.return_value
    probe.rollback = AsyncMock()
    sync = object()
    stages = []

    def step(name):
        stages.append(name)
        if name == failure:
            raise RuntimeError("private diagnostic")

    def upgrade(config, revision):
        assert config.attributes["connection"] is sync and revision == "head"
        step("re-upgrade" if stages else "upgrade")

    def downgrade(config, revision):
        assert config.attributes["connection"] is sync and revision == "base"
        step("downgrade")

    async def execute(statement, parameters=None):
        result = MagicMock()
        if parameters is None:
            result.one.return_value = (
                "wrong" if failure == "database" else "receipts_test",
                "wrong" if failure == "schema" else "public",
            )
        else:
            assert len(parameters["id"]) <= 32
            step("probe")
            result.scalar_one.return_value = failure != "defaults"
        return result

    connection.execute = execute
    connection.run_sync = AsyncMock(side_effect=lambda fn, *args: fn(sync, *args))
    monkeypatch.setattr(runner, "create_async_engine", create)
    monkeypatch.setattr(runner.command, "upgrade", upgrade)
    monkeypatch.setattr(runner.command, "downgrade", downgrade)
    assert await runner.main() == expected
    create.assert_called_once()
    assert create.call_args.args[0] == runner.parse_database_url(_TARGET)
    assert create.call_args.kwargs["connect_args"]["server_settings"]["search_path"] == "public"
    engine.connect.assert_called_once()
    engine.dispose.assert_awaited_once()
    all_stages = ["upgrade", "downgrade", "re-upgrade", "probe"]
    count = 0 if failure in ("database", "schema") else expected or 4
    assert stages == all_stages[:count]
    if count:
        connection.rollback.assert_awaited_once()
    else:
        connection.run_sync.assert_not_awaited()
    if failure is None:
        probe.rollback.assert_awaited_once()
    out, err = capsys.readouterr()
    assert all(value not in out + err for value in ("private", "unrelated", "encoded", "db.example", "://"))
