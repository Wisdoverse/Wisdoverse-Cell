"""Regression for control-plane command connection use on PostgreSQL."""

import hashlib
import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest


@pytest.mark.requires_infra
@pytest.mark.parametrize(
    ("pool", "concurrency", "samples", "extra_args", "dependencies", "pool_timeout"),
    [
        (1, 1, 1, (), 0, None),
        (2, 2, 2, (), 0, None),
        (4, 4, 5, ("--align-run-finalization",), 0, None),
        pytest.param(1, 1, 1, (), 100, 1.5, id="100-dependencies"),
    ],
)
def test_postgres_control_plane_commands_finish_with_one_connection_per_request(
    pool, concurrency, samples, extra_args, dependencies, pool_timeout,
):
    if not os.environ.get("TEST_DATABASE_URL", "").startswith("postgresql+asyncpg://"):
        pytest.skip("Set TEST_DATABASE_URL to an isolated PostgreSQL fixture.")

    if dependencies:
        extra_args = (*extra_args, "--dependencies", str(dependencies))
    expected_pool_timeout = 3 if pool_timeout is None else pool_timeout
    timeout_args = [] if pool_timeout is None else ["--pool-timeout", str(pool_timeout)]
    measured = subprocess.run(
        [
            sys.executable, "-m", "scripts.measure_control_plane_commands",
            "--pool", str(pool), "--concurrency", str(concurrency),
            "--samples", str(samples), "--warmups", "1", *timeout_args, *extra_args,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    result = json.loads(measured.stdout)
    assert result["dependencies"] == dependencies
    assert result["pool_timeout"] == expected_pool_timeout
    driver_path = Path(__file__).parents[2] / "scripts" / "measure_control_plane_commands.py"
    assert result["driver_sha256"] == hashlib.sha256(driver_path.read_bytes()).hexdigest()
    assert len(result["attempts"]) == samples
    assert result["warmup_failures"] == []
    assert result["pool_peak"] <= concurrency
    align_runs = "--align-run-finalization" in extra_args and concurrency > 1
    for index, attempt in enumerate(result["attempts"]):
        assert "failure" not in attempt, attempt
        for name in ("reassign", "artifact", "accept", "close"):
            assert attempt["operations"][name]["checkouts"] == 1
        assert attempt["operations"]["reassign"]["statements"] <= 6
        assert attempt["operations"]["accept"]["statements"] <= 7
        assert attempt["operations"]["close"]["statements"] <= 8
        assert all(operation["peak"] == 1 for operation in attempt["operations"].values())
        run = attempt["operations"]["run"]
        if dependencies:
            assert attempt["operations"]["create"]["statements"] <= 5
            assert run["statements"] <= 47
        assert run["aligned"] == (align_runs and index < samples - samples % concurrency)
        if run["aligned"]:
            assert run["held_at_executor"] == 0
            assert run["held_at_finalizer"] == 1
        else:
            assert "held_at_executor" not in run
            assert "held_at_finalizer" not in run
    cost = result["cost"]
    assert cost["verified_outcomes"] == cost["budget_charge_rows"] == samples
    assert cost["fixture_launch_calls"] == cost["fixture_processes_started"] == samples
    assert cost["failed_attempt_budget_charge_rows"] == cost["failed_attempt_processes_started"] == 0
    assert Decimal(cost["recorded_budget_usd"]) == Decimal(cost["fixture_nominal_usd"]) == Decimal("0.02") * samples
    assert Decimal(cost["recorded_budget_usd_per_verified_outcome"]) == Decimal("0.02")
    assert Decimal(cost["fixture_nominal_usd_per_verified_outcome"]) == Decimal("0.02")
    assert cost["recorded_input_tokens"] == cost["recorded_output_tokens"] == 0
