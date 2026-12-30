import json

import pytest

from scripts.measure_operator_mix import _samples


@pytest.fixture
def make_report():
    def report(rounds):
        samples = []
        for round_index in range(1, rounds):
            for scenario in (
                "accepted", "timeout_replay", "approval_denied", "budget_denied", "cross_company_denied",
            ):
                accepted = scenario in ("accepted", "timeout_replay")
                sample = dict(kind="operator_mix_case", round=round_index, scenario=scenario,
                              accepted=accepted, cost_usd=0.02 if accepted else 0,
                              input_tokens=0, output_tokens=0, workflow_ms=15, commands=[])
                if accepted:
                    sample["acceptance_receipt_ms"] = 10
                samples.append(sample)
        summary = dict(kind="operator_mix_summary", warmup_rounds=1, measured_rounds=rounds - 1,
                       measured_samples=len(samples), measured_mix_ms=20 * len(samples))
        result = dict(status="passed", retry=0, errors=[],
                      stdout=[{"text": json.dumps(row, separators=(",", ":")) + "\n"}
                              for row in [*samples, summary]])
        test = dict(expectedStatus="passed", status="expected", results=[result])
        return {
            "errors": [], "stats": dict(expected=1, skipped=0, flaky=0, unexpected=0),
            "suites": [{"specs": [{"tests": [test]}]}],
        }, test, result, samples

    return report


@pytest.mark.parametrize("rounds", [2, 7], ids=["smoke", "full"])
def test_samples_accepts_complete_report(make_report, rounds):
    report, _, _, samples = make_report(rounds)
    assert _samples(report, rounds)[:-1] == samples


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("stats", "skipped", 1),
        ("stats", "flaky", 1),
        ("test", "status", "skipped"),
        ("result", "retry", 1),
        ("result", "status", "failed"),
        ("result", "stdout", []),
    ],
)
def test_samples_rejects_unsuccessful_result(make_report, section, field, value):
    report, test, result, _ = make_report(2)
    sections = {"stats": report["stats"], "test": test, "result": result}
    sections[section][field] = value
    with pytest.raises(ValueError):
        _samples(report, 2)


@pytest.mark.parametrize(
    ("index", "field", "value"),
    [
        (-1, "measured_samples", 4),
        (0, "accepted", 1),
        (0, "accepted", False),
        (0, "workflow_ms", float("nan")),
        (0, "workflow_ms", float("inf")),
    ],
)
def test_samples_rejects_invalid_output(make_report, index, field, value):
    report, _, result, _ = make_report(2)
    record = json.loads(result["stdout"][index]["text"])
    record[field] = value
    result["stdout"][index]["text"] = json.dumps(record, separators=(",", ":")) + "\n"
    with pytest.raises(ValueError):
        _samples(report, 2)


def test_samples_rejects_out_of_order_cases(make_report):
    report, _, result, _ = make_report(2)
    result["stdout"][0], result["stdout"][1] = result["stdout"][1], result["stdout"][0]
    with pytest.raises(ValueError):
        _samples(report, 2)
