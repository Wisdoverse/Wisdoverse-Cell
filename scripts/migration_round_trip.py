"""Run an Alembic round trip on a disposable PostgreSQL database."""

import asyncio
import logging
import os
import re
import sys
from collections.abc import Callable
from ipaddress import IPv6Address
from urllib.parse import unquote
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, pool, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import create_async_engine

DEFAULT_DATABASE_URL = (
    "postgresql+asyncpg://wisdoverse_cell:wisdoverse_cell"
    "@127.0.0.1:5433/wisdoverse_cell_migration_test"
)
_CREDENTIAL = r"(?:[A-Za-z0-9._~!$&'()*+,;=-]|%[0-9A-Fa-f]{2})"
_HOST_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_TEST_URL = re.compile(
    rf"postgresql\+asyncpg://(?P<user>{_CREDENTIAL}+)"
    rf"(?::(?P<password>{_CREDENTIAL}*))?@"
    rf"(?P<host>{_HOST_LABEL}(?:\.{_HOST_LABEL})*\.?|\[[0-9A-Fa-f:.]+\])"
    r"(?::(?P<port>[0-9]{1,5}))?"
    r"/(?P<database>[A-Za-z0-9_-]{1,58}_test)"
)
_INVALID_URL = "TEST_DATABASE_URL must identify one disposable asyncpg database ending in _test"
_INSERT_PROBE = text(
    """
    INSERT INTO public.qa_acceptance_runs (
        id, agent_name, target_path, trigger, level,
        l0_status, l1_status, l2_status,
        total_checks, l0_failure_count, l1_warning_count,
        duration_seconds, runner_exit_code, raw_report, created_at
    ) VALUES (
        :id, 'qa-agent', '/tmp/round-trip-probe', 'manual', 'l0',
        'PASS', 'PASS', 'PASS', 0, 0, 0,
        0.0, 0, '{}'::jsonb, NOW()
    )
    RETURNING files_changed = '[]'::jsonb AND notification_summary = '{}'::jsonb
    """
)


def parse_database_url(raw: str | None) -> URL:
    """Validate the target before SQLAlchemy can open a connection."""
    match = _TEST_URL.fullmatch(DEFAULT_DATABASE_URL if raw is None else raw)
    if match is None:
        raise ValueError(_INVALID_URL)

    host = match["host"]
    port = int(match["port"] or "5432")
    try:
        if host.startswith("["):
            host = str(IPv6Address(host[1:-1]))
        user = unquote(match["user"], errors="strict")
        password = match["password"]
        if password is not None:
            password = unquote(password, errors="strict")
    except ValueError:
        raise ValueError(_INVALID_URL) from None

    if not 1 <= port <= 65535 or len(host.rstrip(".")) > 253:
        raise ValueError(_INVALID_URL)
    if "\x00" in user or "\x00" in (password or ""):
        raise ValueError(_INVALID_URL)
    return URL.create(
        "postgresql+asyncpg",
        username=user,
        password=password,
        host=host,
        port=port,
        database=match["database"],
    )


def _run_migration(
    connection: Connection,
    migrate: Callable[[Config, str], None],
    revision: str,
) -> None:
    config = Config("alembic.ini", attributes={"connection": connection})
    migrate(config, revision)


async def main() -> int:
    """Use one verified connection for every migration and the insert probe."""
    try:
        url = parse_database_url(os.environ.get("TEST_DATABASE_URL"))
    except ValueError:
        print(f"FAIL: {_INVALID_URL}", file=sys.stderr)
        return 1

    status = 1
    stage = "migration database check"
    try:
        engine = create_async_engine(
            url,
            poolclass=pool.NullPool,
            hide_parameters=True,
            connect_args={"server_settings": {"search_path": "public"}},
        )
        try:
            async with engine.connect() as connection:
                result = await connection.execute(text("SELECT current_database(), current_schema()"))
                if result.one() != (url.database, "public"):
                    raise RuntimeError("Unexpected migration database or schema")
                await connection.rollback()

                for status, stage, migrate, revision in (
                    (1, "alembic upgrade head", command.upgrade, "head"),
                    (2, "alembic downgrade base", command.downgrade, "base"),
                    (3, "alembic upgrade head (re-run)", command.upgrade, "head"),
                ):
                    print(f"==> {stage}")
                    await connection.run_sync(_run_migration, migrate, revision)

                status = 4
                stage = "qa_acceptance_runs JSONB default probe"
                print(f"==> {stage}")
                async with connection.begin() as probe:
                    result = await connection.execute(_INSERT_PROBE, {"id": uuid4().hex})
                    if result.scalar_one() is not True:
                        raise RuntimeError("Unexpected JSONB defaults")
                    await probe.rollback()
        finally:
            await engine.dispose()
    except Exception:
        print(f"FAIL: {stage}", file=sys.stderr)
        return status

    print("==> Migration round-trip OK")
    return 0


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    sys.exit(asyncio.run(main()))
