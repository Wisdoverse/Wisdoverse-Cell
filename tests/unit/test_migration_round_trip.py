import os
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "migration_round_trip.sh"


def _stub(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
    path.chmod(0o755)


def _run(
    tmp_path: Path,
    *,
    database_url: str = "postgresql+asyncpg://rt100_user_marker:rt100_password_marker@rt100_host_marker:5432/rt100_url_db_marker_test",
    postgres_db: str = "rt100_url_db_marker_test",
    fail_stage: str = "",
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    count_file = tmp_path / "alembic-count"
    calls_file = tmp_path / "calls"
    _stub(
        bin_dir / "alembic",
        'count=0\n'
        'if [ -f "$COUNT_FILE" ]; then read count < "$COUNT_FILE"; fi\n'
        'count=$((count + 1))\n'
        'printf \'%s\\n\' "$count" > "$COUNT_FILE"\n'
        'printf \'alembic:%s\\n\' "$count" >> "$CALLS_FILE"\n'
        'if [ "$FAIL_STAGE" = "alembic:$count" ]; then exit 29; fi\n',
    )
    _stub(
        bin_dir / "psql",
        'printf \'psql\\n\' >> "$CALLS_FILE"\n'
        'if [ "$FAIL_STAGE" = psql ]; then exit 31; fi\n',
    )
    _stub(bin_dir / "date", "printf '1700000000000000000\\n'\n")
    _stub(bin_dir / "dirname", "printf '%s\\n' \"${1%/*}\"\n")

    env = {
        **os.environ,
        "PATH": str(bin_dir),
        "COUNT_FILE": str(count_file),
        "CALLS_FILE": str(calls_file),
        "FAIL_STAGE": fail_stage,
        "TEST_DATABASE_URL": database_url,
        "POSTGRES_DB": postgres_db,
        "POSTGRES_HOST": "rt100_host_marker",
        "POSTGRES_USER": "rt100_user_marker",
        "POSTGRES_PASSWORD": "rt100_password_marker",
    }
    result = subprocess.run(
        ["/bin/bash", str(SCRIPT)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=10
    )
    calls = calls_file.read_text(encoding="utf-8").splitlines() if calls_file.exists() else []
    return result, calls


def test_success_does_not_print_database_url_or_synthetic_markers(tmp_path: Path) -> None:
    database_url = "postgresql+asyncpg://rt100_user_marker:rt100_password_marker@rt100_host_marker:5432/rt100_url_db_marker_test"
    result, calls = _run(tmp_path, database_url=database_url)

    assert result.returncode == 0, result.stderr
    assert calls == ["alembic:1", "alembic:2", "alembic:3", "psql"]
    for marker in (database_url, "rt100_user_marker", "rt100_password_marker", "rt100_host_marker", "rt100_url_db_marker_test"):
        assert marker not in result.stdout
        assert marker not in result.stderr


def test_conflicting_database_targets_fail_before_any_migration(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, postgres_db="rt100_conflicting_db_marker")

    assert result.returncode != 0
    assert calls == []


@pytest.mark.parametrize(
    ("fail_stage", "expected_code", "expected_calls"),
    [
        ("alembic:1", 1, ["alembic:1"]),
        ("alembic:2", 2, ["alembic:1", "alembic:2"]),
        ("alembic:3", 3, ["alembic:1", "alembic:2", "alembic:3"]),
        ("psql", 4, ["alembic:1", "alembic:2", "alembic:3", "psql"]),
    ],
)
def test_stage_failures_return_the_documented_status(
    tmp_path: Path, fail_stage: str, expected_code: int, expected_calls: list[str]
) -> None:
    result, calls = _run(tmp_path, fail_stage=fail_stage)

    assert result.returncode == expected_code
    assert calls == expected_calls
