"""Compare matched, unaligned batches from measure_control_plane_commands.py."""

import argparse
import json
import math
import re
from collections import Counter
from decimal import Decimal, DecimalException
from fractions import Fraction
from pathlib import Path
from statistics import median


def _count(record, field, minimum=0):
    value = record[field]
    if type(value) is not int or value < minimum:
        raise ValueError(f"Invalid count for {field}.")
    return value


def _number(record, field):
    value = record[field]
    if type(value) not in (int, float, Decimal) and not (field.endswith("_usd") and isinstance(value, str)):
        raise ValueError(f"Invalid number for {field}.")
    number = Decimal(str(value))
    if not number.is_finite() or number < 0 or not math.isfinite(float(number)) or (number and not float(number)):
        raise ValueError(f"Invalid range for {field}.")
    return number


def _controls(report):
    driver = report["driver_sha256"]
    timeout = _number(report, "pool_timeout")
    dependencies = _count(report, "dependencies")
    rows = report["attempts"]
    if (
        not re.fullmatch("[a-f0-9]{64}", driver) or not timeout or dependencies > 100
        or report["aligned_run_finalization"] is not False or not isinstance(rows, list) or not rows
    ):
        raise ValueError("Check driver identity, pool timeout, dependencies, alignment and sample count.")
    return {
        "driver_sha256": driver,
        "pool_timeout": timeout,
        "pool": _count(report, "pool", 1),
        "dependencies": dependencies,
        "concurrency": _count(report, "concurrency", 1),
        "aligned_run_finalization": False,
        "warmups": _count(report, "warmups"),
        "samples_per_batch": len(rows),
    }


def _collect(report, totals, latencies):
    rows, cost, failures = report["attempts"], report["cost"], report["warmup_failures"]
    elapsed = _number(report, "elapsed_ms")
    if (
        not elapsed or not isinstance(failures, list) or len(failures) > report["warmups"]
        or not all(isinstance(item, str) and item.strip() for item in failures)
    ):
        raise ValueError("Invalid elapsed time or warmup failures.")

    verified = starts = calls = 0
    for index, row in enumerate(rows):
        if _count(row, "index") != index:
            raise ValueError("Attempt indexes must start at zero and be consecutive.")
        operations = row["operations"]
        if not isinstance(operations, dict):
            raise ValueError("An attempt must include its operation records.")
        started = 0
        if "run" in operations:
            run = operations["run"]
            started = _count(run, "fixture_processes_started")
            called = _count(run, "fixture_launch_calls")
            if run["aligned"] is not False or started > called:
                raise ValueError("Invalid fixture starts or aligned run.")
            starts += started
            calls += called

        failed = "failure" in row
        if failed and not (isinstance(row["failure"], str) and row["failure"].strip()):
            raise ValueError("Invalid attempt failure.")
        if "failure_ms" in row:
            _number(row, "failure_ms")
            if not failed:
                raise ValueError("Failure timing requires a failure.")
        accepted = _number(row, "accepted_ms") if "accepted_ms" in row else None
        closed = _number(row, "closed_ms") if "closed_ms" in row else None
        if closed is not None and (not accepted or closed < accepted):
            raise ValueError("Closure must follow acceptance.")
        if not failed:
            if not closed or started != 1:
                raise ValueError("A verified outcome requires one start and both timings.")
            verified += 1
            latencies["accepted_ms"].append(Fraction(accepted))
            latencies["closed_ms"].append(Fraction(closed))

    if verified != _count(cost, "verified_outcomes") or starts != _count(cost, "fixture_processes_started"):
        raise ValueError("Verified outcomes or starts disagree with the attempts.")
    for key, expected in (("fixture_launch_calls", calls), ("failed_attempt_processes_started", starts - verified)):
        if key in cost and _count(cost, key) != expected:
            raise ValueError(f"{key} disagrees with the attempts.")
    nominal = _number(cost, "fixture_nominal_usd")
    if nominal != Decimal("0.02") * starts:
        raise ValueError("Nominal fixture cost disagrees with starts.")
    totals.update(
        attempts=len(rows), verified_outcomes=verified, failed_attempts=len(rows) - verified,
        warmup_failures=len(failures), elapsed_ms=elapsed, fixture_processes_started=starts,
        recorded_budget_usd=_number(cost, "recorded_budget_usd"), fixture_nominal_usd=nominal,
        recorded_input_tokens=_count(cost, "recorded_input_tokens"),
        recorded_output_tokens=_count(cost, "recorded_output_tokens"),
    )


def _summary(reports, controls):
    totals = Counter()
    latencies = {"accepted_ms": [], "closed_ms": []}
    for report in reports:
        if _controls(report) != controls:
            raise ValueError("All batches must use the same driver, controls and sample count.")
        _collect(report, totals, latencies)
    verified, elapsed = totals["verified_outcomes"], totals["elapsed_ms"]
    totals["attempts_per_second"] = totals["attempts"] * 1000 / elapsed
    totals["verified_outcomes_per_hour"] = verified * 3_600_000 / elapsed
    for field in ("fixture_processes_started", "recorded_budget_usd", "fixture_nominal_usd"):
        key = field.removesuffix("_started") + "_per_verified_outcome"
        totals[key] = totals[field] / verified if verified else None
    summary = {k: float(v) if isinstance(v, Decimal) else v for k, v in totals.items()}
    for key, values in latencies.items():
        values.sort()
        summary[key] = {
            "median": median(values) if values else None,
            "p95": values[(95 * len(values) - 1) // 100] if values else None,
        }
    return summary


def compare(baseline, candidate):
    """Pool attempts within each arm and compare verified acceptance times."""
    if not isinstance(baseline, list) or not isinstance(candidate, list) or not baseline or len(baseline) != len(candidate):
        raise ValueError("Supply equal, nonempty lists of reports.")
    try:
        controls = _controls(baseline[0])
        before, after = (_summary(arm, controls) for arm in (baseline, candidate))
    except (KeyError, TypeError, DecimalException, OverflowError) as error:
        raise ValueError("Missing or invalid benchmark field.") from error
    speedup = {}
    for stat in ("median", "p95"):
        a, b = before["accepted_ms"][stat], after["accepted_ms"][stat]
        speedup[stat] = a / b if a and b else None
        for arm in (before, after):
            for key in ("accepted_ms", "closed_ms"):
                value = arm[key][stat]
                arm[key][stat] = float(value) if value is not None else None
    return {
        "configuration": {**controls, "pool_timeout": float(controls["pool_timeout"]), "batches_per_arm": len(baseline)},
        "baseline": before,
        "candidate": after,
        "acceptance_speedup": {k: float(v) if v is not None else None for k, v in speedup.items()},
        "acceptance_100x_met": all(v is not None and v >= 100 for v in speedup.values()),
    }


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON fields.")
    return fields


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("--baseline", "--candidate"):
        parser.add_argument(name, type=Path, nargs="+", action="extend", required=True)
    args = parser.parse_args()
    try:
        paths = [path.resolve() for path in args.baseline + args.candidate]
        if len(set(paths)) != len(paths):
            parser.error("Use a distinct report path for each batch.")
        reports = [
            json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal, object_pairs_hook=_unique_fields)
            for path in paths
        ]
        split = len(args.baseline)
        result = json.dumps(compare(reports[:split], reports[split:]), allow_nan=False)
    except (OSError, ValueError, DecimalException, OverflowError, RuntimeError):
        parser.error("Use valid, comparable reports from the same measurement driver.")
    print(result)


if __name__ == "__main__":
    main()
