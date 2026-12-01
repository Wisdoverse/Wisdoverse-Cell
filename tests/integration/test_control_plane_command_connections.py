"""Regression for control-plane command connection use on PostgreSQL."""

import json
import os
import subprocess
import sys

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
            "--samples", str(concurrency), "--warmups", "0", *extra_args,
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    result = json.loads(measured.stdout)
    assert len(result["attempts"]) == concurrency
    assert result["pool_peak"] <= concurrency
    for attempt in result["attempts"]:
        assert "failure" not in attempt, attempt
        for name in ("reassign", "artifact", "accept", "close"):
            assert attempt["operations"][name]["checkouts"] == 1
        assert all(operation["peak"] == 1 for operation in attempt["operations"].values())
