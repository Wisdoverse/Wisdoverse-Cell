"""Contract tests for comparing synthetic control-plane measurements."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.compare_control_plane_commands import compare

PRIVATE_FAILURE = "synthetic private failure detail"


def _verified(accepted_ms=100, closed_ms=110):
    return {
        "accepted_ms": accepted_ms,
        "closed_ms": closed_ms,
        "operations": {
            "run": {
                "aligned": False,
                "fixture_launch_calls": 1,
                "fixture_processes_started": 1,
            },
        },
    }


def _report(*attempts, elapsed_ms=1000, warmup_failures=()):
    attempts = [{"index": index, **attempt} for index, attempt in enumerate(attempts)]
    starts = sum(
        attempt["operations"].get("run", {}).get("fixture_processes_started", 0)
        for attempt in attempts
    )
    return {
        "pool": 8,
        "pool_timeout": 30,
        "concurrency": 2,
        "dependencies": 0,
        "warmups": 1,
        "aligned_run_finalization": False,
        "driver_sha256": "a" * 64,
        "elapsed_ms": elapsed_ms,
        "attempts": attempts,
        "warmup_failures": list(warmup_failures),
        "cost": {
            "verified_outcomes": sum("failure" not in attempt for attempt in attempts),
            "recorded_budget_usd": f"{starts * 0.02:.2f}",
            "fixture_processes_started": starts,
            "fixture_nominal_usd": f"{starts * 0.02:.2f}",
            "recorded_input_tokens": starts * 10,
            "recorded_output_tokens": starts * 3,
        },
    }


def test_pools_verified_latencies_and_accounts_for_all_measured_attempts():
    baseline = [
        _report(
            _verified(100, 140),
            _verified(500, 550),
            {**_verified(9000, 9800), "failure": f"verify: {PRIVATE_FAILURE}"},
            elapsed_ms=10_000,
        ),
        _report(
            _verified(300, 360),
            _verified(800, 930),
            {"failure": f"create: {PRIVATE_FAILURE}", "failure_ms": 250, "operations": {}},
            elapsed_ms=2000,
            warmup_failures=[PRIVATE_FAILURE],
        ),
    ]
    candidate = [_report(*(_verified() for _ in range(3))) for _ in range(2)]

    result = compare(baseline, candidate)

    assert result["configuration"] == {
        "pool": 8,
        "pool_timeout": 30,
        "concurrency": 2,
        "dependencies": 0,
        "warmups": 1,
        "aligned_run_finalization": False,
        "driver_sha256": "a" * 64,
        "batches_per_arm": 2,
        "samples_per_batch": 3,
    }
    assert result["baseline"] == {
        "attempts": 6,
        "verified_outcomes": 4,
        "failed_attempts": 2,
        "warmup_failures": 1,
        "accepted_ms": {"median": 400, "p95": 800},
        "closed_ms": {"median": 455, "p95": 930},
        "elapsed_ms": 12_000,
        "verified_outcomes_per_hour": 1200,
        "recorded_budget_usd": 0.10,
        "recorded_budget_usd_per_verified_outcome": 0.025,
        "fixture_processes_started": 5,
        "fixture_processes_per_verified_outcome": 1.25,
        "fixture_nominal_usd": 0.10,
        "fixture_nominal_usd_per_verified_outcome": 0.025,
        "recorded_input_tokens": 50,
        "recorded_output_tokens": 15,
        "attempts_per_second": 0.5,
    }
    assert result["candidate"]["verified_outcomes"] == 6
    assert result["candidate"]["warmup_failures"] == 0
    assert result["acceptance_speedup"] == {"median": 4, "p95": 8}
    assert result["acceptance_100x_met"] is False
    assert PRIVATE_FAILURE not in json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("zero_arm", ["baseline", "candidate"])
def test_arm_with_no_verified_outcomes_has_null_latency_and_ratios(zero_arm):
    verified = _report(_verified())
    failed = _report({**_verified(), "failure": PRIVATE_FAILURE})
    arms = {"baseline": [verified], "candidate": [verified]}
    arms[zero_arm] = [failed]

    result = compare(**arms)
    summary = result[zero_arm]

    assert summary["verified_outcomes"] == summary["verified_outcomes_per_hour"] == 0
    assert summary["failed_attempts"] == summary["fixture_processes_started"] == 1
    assert summary["recorded_budget_usd"] == 0.02
    assert summary["accepted_ms"] == summary["closed_ms"] == {"median": None, "p95": None}
    assert summary["recorded_budget_usd_per_verified_outcome"] is None
    assert summary["fixture_processes_per_verified_outcome"] is None
    assert result["acceptance_speedup"] == {"median": None, "p95": None}
    assert result["acceptance_100x_met"] is False


@pytest.mark.parametrize(
    ("median", "p95", "met"),
    [(10, 12, True), (10.01, 12, False), (10, 12.01, False)],
)
def test_acceptance_target_requires_both_latencies_at_most_one_percent(median, p95, met):
    baseline = _report(
        *(_verified(value, value + 100) for value in (800, 1000, 1200)), elapsed_ms=4000
    )
    candidate = _report(*(_verified(value, 200) for value in (8, median, p95)))

    result = compare([baseline], [candidate])

    assert result["candidate"]["accepted_ms"] == {"median": median, "p95": p95}
    assert result["acceptance_100x_met"] is met


def test_rejects_empty_or_unequal_arm_batches():
    report = _report(_verified())
    with pytest.raises(ValueError):
        compare([], [])
    with pytest.raises(ValueError):
        compare([report], [report, report])


@pytest.mark.parametrize(
    ("key", "changed"),
    [
        ("pool", 4),
        ("pool_timeout", 12),
        ("concurrency", 3),
        ("dependencies", 1),
        ("warmups", 2),
        ("driver_sha256", "b" * 64),
    ],
)
def test_rejects_configuration_drift_in_any_batch(key, changed):
    report = _report(_verified())

    with pytest.raises(ValueError):
        compare([report, report], [report, {**report, key: changed}])


def test_rejects_different_actual_sample_counts():
    report = _report(_verified())
    larger = _report(_verified(), _verified())

    with pytest.raises(ValueError):
        compare([report, report], [report, larger])


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("report", "attempts", []),
        ("report", "pool", 0),
        ("report", "pool_timeout", 0),
        ("report", "pool_timeout", float("inf")),
        ("report", "concurrency", True),
        ("report", "dependencies", -1),
        ("report", "warmups", 1.5),
        ("report", "warmup_failures", [PRIVATE_FAILURE, PRIVATE_FAILURE]),
        ("report", "aligned_run_finalization", True),
        ("report", "driver_sha256", "a" * 63),
        ("report", "driver_sha256", "z" * 64),
        ("report", "elapsed_ms", 0),
        ("report", "elapsed_ms", float("nan")),
        ("attempt", "accepted_ms", float("inf")),
        ("attempt", "accepted_ms", 0),
        ("attempt", "closed_ms", float("nan")),
        ("attempt", "closed_ms", -1),
        ("attempt", "closed_ms", 99),
        ("attempt", "index", 1),
        ("attempt", "failure", None),
        ("cost", "verified_outcomes", True),
        ("cost", "verified_outcomes", 0),
        ("cost", "fixture_processes_started", -1),
        ("cost", "fixture_processes_started", 2),
        ("cost", "recorded_input_tokens", -1),
        ("cost", "fixture_nominal_usd", "-0.02"),
        ("cost", "recorded_budget_usd", "NaN"),
    ],
)
def test_rejects_malformed_or_diagnostic_reports(section, key, value):
    report = _report(_verified())
    sections = {"report": report, "attempt": report["attempts"][0], "cost": report["cost"]}
    sections[section][key] = value

    with pytest.raises(ValueError):
        compare([report], [report])


@pytest.mark.parametrize("valid", [True, False])
def test_cli_compares_multiple_reports_per_arm(tmp_path, valid):
    baseline = [_report(_verified(100, 120)), _report(_verified(200, 220))]
    candidate = [_report(_verified(90, 110)), _report(_verified(80, 100))]
    if not valid:
        candidate[1]["elapsed_ms"] = PRIVATE_FAILURE
    args = [sys.executable, "-m", "scripts.compare_control_plane_commands"]
    for arm, reports in (("baseline", baseline), ("candidate", candidate)):
        args.append(f"--{arm}")
        for index, report in enumerate(reports):
            path = tmp_path / f"{arm}-{index}.json"
            path.write_text(json.dumps(report), encoding="utf-8")
            args.append(str(path))

    result = subprocess.run(
        args, cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=30
    )

    if valid:
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == compare(baseline, candidate)
    else:
        assert result.returncode != 0
        assert not result.stdout
        assert PRIVATE_FAILURE not in result.stderr


def test_p95_uses_nearest_rank_and_keeps_unbilled_starts():
    batch = _report(*(_verified(i, i + 1) for i in range(1, 21)))
    unbilled = _report({**_verified(), "failure": PRIVATE_FAILURE}, *batch["attempts"][1:])
    unbilled["cost"]["recorded_budget_usd"] = "0.38"
    result = compare([batch], [unbilled])
    assert result["baseline"]["accepted_ms"] == {"median": 10.5, "p95": 19}
    assert result["candidate"]["recorded_budget_usd_per_verified_outcome"] == pytest.approx(0.02)
    assert result["candidate"]["fixture_nominal_usd_per_verified_outcome"] == pytest.approx(0.40 / 19)


@pytest.mark.parametrize(("candidate", "met"), [(7.96, True), (7.96001, False)])
def test_target_uses_the_unrounded_ratio(candidate, met):
    a = _report(_verified(796, 800))
    b = _report(_verified(candidate, 8))
    assert compare([a], [b])["acceptance_100x_met"] is met


def test_cli_rejects_reuse_of_a_batch(tmp_path):
    source = tmp_path / "report.json"
    source.write_text(json.dumps(_report(_verified())), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "scripts.compare_control_plane_commands", "--baseline", source, "--candidate", source],
        capture_output=True, timeout=30,
    )
    assert result.returncode != 0
    assert not result.stdout
