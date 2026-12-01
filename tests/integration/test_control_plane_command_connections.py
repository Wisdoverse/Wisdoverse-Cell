"""Regression for control-plane command connection use on PostgreSQL."""

import json
import os
import subprocess
import sys
from decimal import Decimal

import pytest


@pytest.mark.requires_infra
@pytest.mark.parametrize(
    ("pool", "concurrency", "extra_args"),
    [(1, 1, ()), (4, 4, ("--align-run-finalization",))],
)
def test_postgres_control_plane_commands_finish_with_one_connection_per_request(
    pool, concurrency, extra_args,
):
    if not os.environ.get("TEST_DATABASE_URL", "").startswith("postgresql+asyncpg://"):
        pytest.skip("Set TEST_DATABASE_URL to an isolated PostgreSQL fixture.")

    measured = subprocess.run(
        [
            sys.executable, "-m", "scripts.measure_control_plane_commands",
            "--pool", str(pool), "--concurrency", str(concurrency),
            "--samples", str(concurrency), "--warmups", "1" if concurrency == 1 else "0", *extra_args,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    result = json.loads(measured.stdout)
    assert len(result["attempts"]) == concurrency
    assert result["warmup_failures"] == []
    assert result["pool_peak"] <= concurrency
    for attempt in result["attempts"]:
        assert "failure" not in attempt, attempt
        for name in ("reassign", "artifact", "accept", "close"):
            assert attempt["operations"][name]["checkouts"] == 1
        assert all(operation["peak"] == 1 for operation in attempt["operations"].values())
    cost = result["cost"]
    assert cost["verified_outcomes"] == cost["budget_charge_rows"] == concurrency
    assert cost["fixture_launch_calls"] == cost["fixture_processes_started"] == concurrency
    assert cost["failed_attempt_budget_charge_rows"] == cost["failed_attempt_processes_started"] == 0
    assert Decimal(cost["recorded_budget_usd"]) == Decimal(cost["fixture_nominal_usd"]) == Decimal("0.02") * concurrency
    assert Decimal(cost["recorded_budget_usd_per_verified_outcome"]) == Decimal("0.02")
    assert Decimal(cost["fixture_nominal_usd_per_verified_outcome"]) == Decimal("0.02")
    assert cost["recorded_input_tokens"] == cost["recorded_output_tokens"] == 0
