"""Regression tests for the `qa_acceptance_runs` JSONB server defaults.

Migration `20260517_qa_acceptance_runs_defaults` added defaults for
`files_changed` and `notification_summary`.
Raw SQL inserts check that omitted columns use their defaults and explicit
values survive a commit.

Run ``make migration-test`` before running this file.
"""

from __future__ import annotations

import json
import os
import uuid
from itertools import product

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.requires_infra, pytest.mark.asyncio]


def _test_database_url() -> str:
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5433")
    db = os.environ.get("POSTGRES_DB", "wisdoverse-cell_test")
    user = os.environ.get("POSTGRES_USER", "test")
    password = os.environ.get("POSTGRES_PASSWORD", "test")
    return f"postgresql+asyncpg://{user}:{password}@{host}:{port}/{db}"


async def _ensure_table(engine, table: str) -> None:
    async with engine.connect() as conn:
        present = await conn.run_sync(lambda c: sa.inspect(c).has_table(table, schema="public"))
    if not present:
        pytest.skip(
            f"{table} not present — run `alembic upgrade head` against the "
            "test database before this test"
        )


async def test_insert_with_omitted_jsonb_columns_uses_server_defaults():
    """Check all combinations of omitted and supplied JSONB columns."""
    engine = create_async_engine(_test_database_url())
    try:
        await _ensure_table(engine, "qa_acceptance_runs")

        for include_files, include_summary in product((False, True), repeat=2):
            run_id = f"run_test_{uuid.uuid4().hex[:12]}"
            supplied = {}
            if include_files:
                supplied["files_changed"] = ["src/changed.py"]
            if include_summary:
                supplied["notification_summary"] = {"sent": True, "count": 1}
            columns = "".join(f", {column}" for column in supplied)
            values = "".join(f", CAST(:{column} AS jsonb)" for column in supplied)
            params = {
                "id": run_id,
                **{column: json.dumps(value) for column, value in supplied.items()},
            }

            async with engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        f"""
                        INSERT INTO public.qa_acceptance_runs (
                            id, agent_name, target_path, trigger, level,
                            l0_status, l1_status, l2_status,
                            total_checks, l0_failure_count, l1_warning_count,
                            duration_seconds, runner_exit_code,
                            raw_report, created_at{columns}
                        ) VALUES (
                            :id, 'qa-agent', '/tmp/regression-probe', 'manual', 'l0',
                            'PASS', 'PASS', 'PASS', 0, 0, 0,
                            0.0, 0,
                            '{{}}'::jsonb, NOW(){values}
                        )
                        """
                    ),
                    params,
                )

            async with engine.begin() as conn:
                result = await conn.execute(
                    sa.text(
                        "DELETE FROM public.qa_acceptance_runs WHERE id = :id "
                        "RETURNING files_changed::text, notification_summary::text"
                    ),
                    {"id": run_id},
                )

            files_changed, notification_summary = result.one()
            assert json.loads(files_changed) == supplied.get("files_changed", []), supplied
            # Python equality treats a JSON boolean and the corresponding integer as equal.
            expected = supplied.get("notification_summary", {})
            assert json.dumps(json.loads(notification_summary), sort_keys=True) == json.dumps(
                expected, sort_keys=True
            )
    finally:
        await engine.dispose()


async def test_qa_acceptance_runs_server_defaults_declared_in_schema():
    """Schema-level assertion: the JSONB columns must carry server defaults.

    Catches the case where the migration is dropped — even if the table
    exists at all, the columns must still report a ``server_default``.
    """
    engine = create_async_engine(_test_database_url())
    try:
        await _ensure_table(engine, "qa_acceptance_runs")
        async with engine.connect() as conn:
            columns = await conn.run_sync(
                lambda c: {
                    col["name"]: col
                    for col in sa.inspect(c).get_columns("qa_acceptance_runs", schema="public")
                }
            )
    finally:
        await engine.dispose()

    files_default = columns["files_changed"].get("default") or ""
    notification_default = columns["notification_summary"].get("default") or ""
    assert "[]" in files_default, (
        f"files_changed missing JSONB default; got default={files_default!r}"
    )
    assert "{}" in notification_default, (
        f"notification_summary missing JSONB default; got default={notification_default!r}"
    )
