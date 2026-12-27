"""Compare matched batches from the synthetic Control Plane measurement."""

import argparse
import json
import math
import re
from collections.abc import Sequence
from decimal import Decimal, DecimalException, InvalidOperation, localcontext
from pathlib import Path

FIXTURE_COST_USD = Decimal("0.02")


def _object(value, field):
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object.")
    return value


def _count(record, field, minimum=0):
    value = record.get(field)
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field} must be an integer of at least {minimum}.")
    return value


def _finite_float(value):
    result = float(value)
    if not math.isfinite(result) or (value and not result):
        raise ValueError("A benchmark number is outside the output range.")
    return result


def _number(record, field, *, money=False):
    value = record.get(field)
    if type(value) not in (int, float, Decimal) and not (money and isinstance(value, str)):
        raise ValueError(f"{field} must be a number.")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"{field} must be a number.") from None
    if not number.is_finite() or number < 0:
        raise ValueError(f"{field} must be finite and nonnegative.")
    _finite_float(number)
    return number or Decimal(0)


def _controls(report):
    report = _object(report, "Report")
    if report.get("aligned_run_finalization") is not False:
        raise ValueError("Use reports with aligned_run_finalization set to false.")
    driver = report.get("driver_sha256")
    if not isinstance(driver, str) or re.fullmatch(r"[a-f0-9]{64}", driver) is None:
        raise ValueError("driver_sha256 must be a lowercase SHA-256 digest.")
    timeout = _number(report, "pool_timeout")
    if not timeout:
        raise ValueError("pool_timeout must be positive.")
    dependencies = _count(report, "dependencies")
    if dependencies > 100:
        raise ValueError("dependencies must be at most 100.")
    attempts = report.get("attempts")
    if not isinstance(attempts, list) or not attempts:
        raise ValueError("attempts must be a nonempty array.")
    return {
        "pool": _count(report, "pool", 1),
        "pool_timeout": timeout,
        "concurrency": _count(report, "concurrency", 1),
        "dependencies": dependencies,
        "warmups": _count(report, "warmups"),
        "aligned_run_finalization": False,
        "driver_sha256": driver,
        "samples_per_batch": len(attempts),
    }


def _failure(value):
    return isinstance(value, str) and bool(value.strip())


def _attempts(rows, latencies):
    verified = launches = starts = 0
    for index, row in enumerate(rows):
        row = _object(row, "Attempt")
        if _count(row, "index") != index:
            raise ValueError("Attempt indexes must be consecutive and start at zero.")
        failed = "failure" in row
        if failed and not _failure(row["failure"]):
            raise ValueError("failure must be a nonempty string.")
        operations = _object(row.get("operations"), "operations")
        started = 0
        if "run" in operations:
            run = _object(operations["run"], "Run operation")
            if run.get("aligned") is not False:
                raise ValueError("Use reports with run alignment disabled.")
            called = _count(run, "fixture_launch_calls")
            started = _count(run, "fixture_processes_started")
            if started > called:
                raise ValueError("Fixture starts exceed launch calls.")
            launches += called
            starts += started

        accepted = _number(row, "accepted_ms") if "accepted_ms" in row or not failed else None
        closed = _number(row, "closed_ms") if "closed_ms" in row or not failed else None
        if closed is not None and (accepted is None or closed < accepted):
            raise ValueError("closed_ms requires an earlier or equal accepted_ms.")
        if "failure_ms" in row:
            _number(row, "failure_ms")
            if not failed:
                raise ValueError("failure_ms requires a failure.")
        if not failed:
            if started != 1:
                raise ValueError("A verified attempt must start one fixture process.")
            verified += 1
            latencies["accepted_ms"].append(accepted)
            latencies["closed_ms"].append(closed)
    return verified, launches, starts


def _latency_stats(values):
    if not values:
        return {"median": None, "p95": None}
    values.sort()
    size = len(values)
    lower, upper = values[(size - 1) // 2], values[size // 2]
    with localcontext() as context:
        exponent = min(lower.as_tuple().exponent, upper.as_tuple().exponent)
        context.prec = max(lower.adjusted(), upper.adjusted()) - exponent + 3
        return {"median": (lower + upper) / 2, "p95": values[(95 * size + 99) // 100 - 1]}


def _summarize(reports, controls):
    latencies = {"accepted_ms": [], "closed_ms": []}
    attempts = verified = warmup_failures = starts = input_tokens = output_tokens = 0
    elapsed = budget = nominal = Decimal(0)
    for report in reports:
        if _controls(report) != controls:
            raise ValueError("All reports must use matching controls and sample counts.")
        rows = report["attempts"]
        failures = report.get("warmup_failures")
        if (
            not isinstance(failures, list)
            or len(failures) > controls["warmups"]
            or not all(_failure(failure) for failure in failures)
        ):
            raise ValueError("warmup_failures must contain at most one failure per warmup.")
        batch_elapsed = _number(report, "elapsed_ms")
        if not batch_elapsed:
            raise ValueError("elapsed_ms must be positive.")

        batch_verified, batch_launches, batch_starts = _attempts(rows, latencies)
        cost = _object(report.get("cost"), "cost")
        for field, expected in {
            "verified_outcomes": batch_verified,
            "fixture_processes_started": batch_starts,
        }.items():
            if _count(cost, field) != expected:
                raise ValueError(f"{field} must match the measured attempts.")
        for field, expected in {
            "fixture_launch_calls": batch_launches,
            "failed_attempt_processes_started": batch_starts - batch_verified,
        }.items():
            if field in cost and _count(cost, field) != expected:
                raise ValueError(f"{field} must match the measured attempts.")
        batch_nominal = _number(cost, "fixture_nominal_usd", money=True)
        if batch_nominal != FIXTURE_COST_USD * batch_starts:
            raise ValueError("fixture_nominal_usd must match the fixture process count.")

        attempts += len(rows)
        verified += batch_verified
        warmup_failures += len(failures)
        starts += batch_starts
        input_tokens += _count(cost, "recorded_input_tokens")
        output_tokens += _count(cost, "recorded_output_tokens")
        elapsed += batch_elapsed
        budget += _number(cost, "recorded_budget_usd", money=True)
        nominal += batch_nominal

    accepted = _latency_stats(latencies["accepted_ms"])
    closed = _latency_stats(latencies["closed_ms"])
    summary = {
        "attempts": attempts,
        "verified_outcomes": verified,
        "failed_attempts": attempts - verified,
        "warmup_failures": warmup_failures,
        "accepted_ms": {
            stat: _finite_float(value) if value is not None else None
            for stat, value in accepted.items()
        },
        "closed_ms": {
            stat: _finite_float(value) if value is not None else None
            for stat, value in closed.items()
        },
        "elapsed_ms": _finite_float(elapsed),
        "verified_outcomes_per_hour": _finite_float(verified * 3_600_000 / elapsed),
        "recorded_budget_usd": _finite_float(budget),
        "recorded_budget_usd_per_verified_outcome": (
            _finite_float(budget / verified) if verified else None
        ),
        "fixture_processes_started": starts,
        "fixture_processes_per_verified_outcome": starts / verified if verified else None,
        "fixture_nominal_usd": _finite_float(nominal),
        "fixture_nominal_usd_per_verified_outcome": (
            _finite_float(nominal / verified) if verified else None
        ),
        "recorded_input_tokens": input_tokens,
        "recorded_output_tokens": output_tokens,
        "attempts_per_second": _finite_float(attempts * 1000 / elapsed),
    }
    return summary, accepted


def _meets_target(baseline, candidate):
    if baseline["median"] is None or candidate["median"] is None:
        return False
    with localcontext() as context:
        context.prec = max(len(value.as_tuple().digits) for value in candidate.values()) + 2
        return all(value * 100 <= baseline[stat] for stat, value in candidate.items())


def compare(baseline, candidate):
    """Validate and aggregate a nonempty sequence of reports for each arm."""
    if (
        not isinstance(baseline, Sequence)
        or not isinstance(candidate, Sequence)
        or not baseline
        or len(baseline) != len(candidate)
    ):
        raise ValueError("Supply the same positive number of batches for both arms.")
    controls = _controls(baseline[0])
    baseline_summary, baseline_latency = _summarize(baseline, controls)
    candidate_summary, candidate_latency = _summarize(candidate, controls)
    return {
        "configuration": {
            **controls,
            "pool_timeout": _finite_float(controls["pool_timeout"]),
            "batches_per_arm": len(baseline),
        },
        "baseline": baseline_summary,
        "candidate": candidate_summary,
        "acceptance_100x_met": _meets_target(baseline_latency, candidate_latency),
    }


def _parse_object(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("A report contains duplicate JSON fields.")
    return fields


def _reject_constant(_value):
    raise ValueError("A report contains a nonfinite JSON number.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, nargs="+", action="extend", required=True)
    parser.add_argument("--candidate", type=Path, nargs="+", action="extend", required=True)
    args = parser.parse_args()
    try:
        paths = [path.resolve() for path in args.baseline + args.candidate]
        if len(set(paths)) != len(paths):
            parser.error("Use a distinct report path for each batch.")
        reports = [
            json.loads(
                path.read_text(encoding="utf-8"),
                parse_float=Decimal,
                parse_constant=_reject_constant,
                object_pairs_hook=_parse_object,
            )
            for path in paths
        ]
    except (OSError, ValueError, DecimalException, RuntimeError):
        parser.error("Could not read the benchmark reports as JSON objects.")
    split = len(args.baseline)
    try:
        output = json.dumps(compare(reports[:split], reports[split:]), allow_nan=False)
    except (ValueError, DecimalException, OverflowError):
        parser.error("The benchmark reports do not contain a valid matched comparison.")
    print(output)


if __name__ == "__main__":
    main()
