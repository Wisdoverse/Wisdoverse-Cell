"""Tests for deterministic fixed-case evolution evaluation comparisons."""

from __future__ import annotations

from decimal import Decimal
from itertools import permutations, product

import pytest
from pydantic import ValidationError

from shared.evolution.evaluation_batch import (
    EvalCase,
    EvalResult,
    EvaluationBatch,
    EvaluationPolicy,
    compare_evaluations,
)


def _batch(
    *,
    evaluation_id: str,
    config_revision: str,
    results: tuple[EvalResult, ...],
    cases: tuple[EvalCase, ...] | None = None,
    budget_usd: float = 10.0,
) -> EvaluationBatch:
    return EvaluationBatch(
        evaluation_id=evaluation_id,
        dataset_revision="synthetic-v1",
        config_revision=config_revision,
        budget_usd=budget_usd,
        cases=cases or (EvalCase(case_id="case-1", case_revision="1"),),
        results=results,
    )


def _result(
    *,
    result_id: str,
    case_id: str = "case-1",
    config_revision: str,
    accepted: bool = True,
    quality: float = 0.9,
    cost: float = 1.0,
    latency_ms: float = 100.0,
    human_interventions: int = 0,
    policy_denied: bool = False,
    policy_violation: bool = False,
) -> EvalResult:
    return EvalResult(
        result_id=result_id,
        case_id=case_id,
        config_revision=config_revision,
        accepted=accepted,
        quality=quality,
        total_attempt_cost_usd=cost,
        latency_ms=latency_ms,
        human_interventions=human_interventions,
        policy_denied=policy_denied,
        policy_violation=policy_violation,
    )


def _eligible_policy(**overrides) -> EvaluationPolicy:
    values = {
        "minimum_sample_count": 1,
        "minimum_candidate_accepted_quality": 0.8,
        "maximum_cost_per_accepted_outcome_usd": 5.0,
    }
    values.update(overrides)
    return EvaluationPolicy(**values)


@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("policy_denied", [False, True])
@pytest.mark.parametrize("policy_violation", [False, True])
@pytest.mark.parametrize("expects_denial", [False, True])
def test_policy_flags_preserve_counts_and_block_violations_543(
    accepted: bool, policy_denied: bool, policy_violation: bool, expects_denial: bool
) -> None:
    flags = dict(
        accepted=accepted,
        policy_denied=policy_denied,
        policy_violation=policy_violation,
    )
    if accepted and policy_denied:
        with pytest.raises(ValidationError, match="accepted and policy_denied"):
            _result(result_id="candidate", config_revision="v2", **flags)
        return

    result = _result(result_id="candidate", config_revision="v2", **flags)
    assert result.model_dump(include=set(flags)) == flags

    cases = (EvalCase(case_id="case-1", case_revision="1", expects_policy_denial=expects_denial),)
    baseline = _batch(
        evaluation_id="baseline",
        config_revision="v1",
        cases=cases,
        results=(
            _result(
                result_id="baseline",
                config_revision="v1",
                accepted=not expects_denial,
                policy_denied=expects_denial,
            ),
        ),
    )
    candidate = _batch(
        evaluation_id="candidate",
        config_revision="v2",
        cases=cases,
        results=(result,),
    )
    comparison = compare_evaluations(baseline, candidate, _eligible_policy())

    assert comparison.candidate.accepted_count == int(accepted)
    assert comparison.candidate.policy_denial_count == int(policy_denied)
    missed_denial = expects_denial and not policy_denied
    violation_count = int(policy_violation) + int(missed_denial)
    assert comparison.candidate.policy_denial_failures == int(missed_denial)
    assert comparison.candidate.policy_violation_count == violation_count
    assert ("candidate_policy_violations" in comparison.reasons) == bool(violation_count)
    assert comparison.eligible == (accepted and violation_count == 0)


def test_expected_policy_denials_count_cost_and_interventions_without_acceptance() -> None:
    cases = (EvalCase(case_id="denied", case_revision="1", expects_policy_denial=True),)

    def denied_batch(revision):
        return _batch(
            evaluation_id=f"eval-{revision}",
            config_revision=revision,
            cases=cases,
            results=(_result(
                result_id=f"denial-{revision}", config_revision=revision, case_id="denied",
                accepted=False, policy_denied=True, cost=2.0, latency_ms=300,
                human_interventions=1,
            ),),
        )

    comparison = compare_evaluations(denied_batch("v1"), denied_batch("v2"), _eligible_policy())
    assert not comparison.eligible
    assert "candidate_has_no_accepted_outcomes" in comparison.reasons
    for arm in (comparison.baseline, comparison.candidate):
        assert arm.sample_count == arm.policy_denial_count == 1
        assert arm.accepted_count == arm.policy_violation_count == 0
        assert arm.accepted_outcome_rate == 0
        assert arm.cost_per_accepted_outcome_usd is None
        assert arm.total_attempt_cost_usd == 2.0
        assert arm.total_human_interventions == 1
        assert arm.mean_latency_ms == 300


def test_unreported_policy_case_blocks_comparison_even_when_samples_meet_minimum() -> None:
    cases = (
        EvalCase(case_id="case-1", case_revision="1"),
        EvalCase(case_id="denied", case_revision="1", expects_policy_denial=True),
    )
    baseline = _batch(
        evaluation_id="baseline",
        config_revision="v1",
        cases=cases,
        results=(_result(result_id="b", config_revision="v1"),),
    )
    candidate = _batch(
        evaluation_id="candidate",
        config_revision="v2",
        cases=cases,
        results=(_result(result_id="c", config_revision="v2"),),
    )
    comparison = compare_evaluations(baseline, candidate, _eligible_policy())
    assert not comparison.eligible
    assert "baseline_evaluation_incomplete" in comparison.reasons
    assert "candidate_evaluation_incomplete" in comparison.reasons


def test_quality_regression_blocks_candidate_above_declared_minimum() -> None:
    baseline = _batch(
        evaluation_id="baseline",
        config_revision="v1",
        results=(_result(result_id="b", config_revision="v1", quality=0.95),),
    )
    candidate = _batch(
        evaluation_id="candidate",
        config_revision="v2",
        results=(_result(result_id="c", config_revision="v2", quality=0.85),),
    )
    comparison = compare_evaluations(baseline, candidate, _eligible_policy())
    assert not comparison.eligible
    assert "candidate_quality_regression" in comparison.reasons


def test_failed_attempt_and_retry_cost_is_included_in_cost_per_accepted_outcome() -> None:
    cases = (
        EvalCase(case_id="case-1", case_revision="1"),
        EvalCase(case_id="case-2", case_revision="1"),
    )
    baseline = _batch(
        evaluation_id="baseline-eval",
        config_revision="skill-v1",
        cases=cases,
        results=(
            _result(result_id="b-1", config_revision="skill-v1", cost=2),
            _result(
                result_id="b-2",
                case_id="case-2",
                config_revision="skill-v1",
                accepted=False,
                cost=3,
            ),
        ),
    )
    candidate = _batch(
        evaluation_id="candidate-eval",
        config_revision="skill-v2",
        cases=cases,
        results=(
            _result(result_id="c-1", config_revision="skill-v2", cost=2),
            _result(
                result_id="c-2",
                case_id="case-2",
                config_revision="skill-v2",
                accepted=False,
                # This aggregate includes a failed first attempt and a retry.
                cost=7,
            ),
        ),
    )

    comparison = compare_evaluations(baseline, candidate, _eligible_policy())

    assert comparison.candidate.total_attempt_cost_usd == 9
    assert comparison.candidate.cost_per_accepted_outcome_usd == 9
    assert comparison.candidate.accepted_count == 1
    assert comparison.candidate.policy_denial_failures == 0
    assert comparison.is_live_model_benchmark is False


def test_zero_accepted_outcomes_have_null_cost_and_block_promotion() -> None:
    baseline = _batch(
        evaluation_id="baseline-eval",
        config_revision="v1",
        results=(_result(result_id="b", config_revision="v1"),),
    )
    candidate = _batch(
        evaluation_id="candidate-eval",
        config_revision="v2",
        results=(
            _result(
                result_id="c",
                config_revision="v2",
                accepted=False,
                quality=0.0,
                cost=4.0,
            ),
        ),
    )

    comparison = compare_evaluations(baseline, candidate, _eligible_policy())

    assert comparison.candidate.cost_per_accepted_outcome_usd is None
    assert comparison.candidate.accepted_outcome_rate == 0
    assert "candidate_has_no_accepted_outcomes" in comparison.reasons
    assert not comparison.eligible


def test_case_or_config_revision_mismatch_blocks_comparison() -> None:
    baseline = _batch(
        evaluation_id="baseline-eval",
        config_revision="v1",
        cases=(EvalCase(case_id="case-1", case_revision="1"),),
        results=(_result(result_id="b", config_revision="v1"),),
    )
    candidate = _batch(
        evaluation_id="candidate-eval",
        config_revision="v1",
        cases=(EvalCase(case_id="case-1", case_revision="2"),),
        results=(_result(result_id="c", config_revision="v1"),),
    )

    comparison = compare_evaluations(baseline, candidate, _eligible_policy())

    assert "evaluation_cases_mismatch" in comparison.reasons
    assert "config_revisions_must_differ" in comparison.reasons
    assert comparison.dataset_revision == "synthetic-v1"
    assert not comparison.eligible


def test_declared_quality_cost_and_sample_thresholds_are_enforced() -> None:
    baseline = _batch(
        evaluation_id="baseline-eval",
        config_revision="v1",
        results=(_result(result_id="b", config_revision="v1"),),
    )
    candidate = _batch(
        evaluation_id="candidate-eval",
        config_revision="v2",
        results=(
            _result(
                result_id="c",
                config_revision="v2",
                quality=0.6,
                cost=8,
                human_interventions=2,
            ),
        ),
    )

    comparison = compare_evaluations(
        baseline,
        candidate,
        _eligible_policy(
            minimum_sample_count=2,
            minimum_candidate_accepted_quality=0.7,
            maximum_cost_per_accepted_outcome_usd=5,
            maximum_total_attempt_cost_usd=7,
        ),
    )

    assert "candidate_sample_count_below_minimum" in comparison.reasons
    assert "candidate_quality_below_minimum" in comparison.reasons
    assert "candidate_cost_per_accepted_outcome_exceeds_maximum" in comparison.reasons
    assert "candidate_total_attempt_cost_exceeds_maximum" in comparison.reasons
    assert comparison.candidate.total_human_interventions == 2
    assert comparison.candidate.mean_latency_ms == 100


def test_wilson_interval_edge_values_and_empty_arm() -> None:
    empty = _batch(
        evaluation_id="empty",
        config_revision="v1",
        results=(),
    )
    all_success = _batch(
        evaluation_id="success",
        config_revision="v2",
        results=(_result(result_id="s", config_revision="v2"),),
    )
    all_failure = _batch(
        evaluation_id="failure",
        config_revision="v3",
        results=(
            _result(
                result_id="f",
                config_revision="v3",
                accepted=False,
                quality=0,
            ),
        ),
    )

    empty_comparison = compare_evaluations(empty, all_success, _eligible_policy())
    success_comparison = compare_evaluations(all_failure, all_success, _eligible_policy())
    failure_comparison = compare_evaluations(all_success, all_failure, _eligible_policy())

    assert empty_comparison.baseline.accepted_outcome_rate is None
    assert empty_comparison.baseline.accepted_outcome_rate_95_ci.lower is None
    assert empty_comparison.baseline.accepted_outcome_rate_95_ci.upper is None
    assert success_comparison.candidate.accepted_outcome_rate_95_ci.lower == pytest.approx(
        0.20654931437723745
    )
    assert success_comparison.candidate.accepted_outcome_rate_95_ci.upper == 1
    assert failure_comparison.candidate.accepted_outcome_rate_95_ci.lower == 0
    assert failure_comparison.candidate.accepted_outcome_rate_95_ci.upper == pytest.approx(
        0.7934506856227626
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("quality", float("nan")),
        ("quality", float("inf")),
        ("total_attempt_cost_usd", -0.01),
        ("latency_ms", -1),
        ("human_interventions", -1),
    ],
)
def test_result_rejects_invalid_numeric_values(field: str, value: float) -> None:
    payload = {
        "result_id": "r1",
        "case_id": "case-1",
        "config_revision": "v1",
        "accepted": True,
        "quality": 0.8,
        "total_attempt_cost_usd": 1,
        "latency_ms": 100,
        "human_interventions": 0,
        field: value,
    }

    with pytest.raises(ValidationError):
        EvalResult.model_validate(payload)


def _numeric_batch(
    revision: str,
    costs: tuple[float, ...] = (0.0, 0.0),
    *,
    accepted_count: int = 2,
    budget: float = 1.0,
    qualities: tuple[float, ...] | None = None,
    latency_ms: float = 100.0,
    reverse: bool = False,
) -> EvaluationBatch:
    cases = tuple(
        EvalCase(case_id=f"case-{index}", case_revision="1") for index in range(len(costs))
    )
    results = tuple(
        _result(
            result_id=f"{revision}-{case.case_id}",
            config_revision=revision,
            case_id=case.case_id,
            accepted=index < accepted_count,
            cost=cost,
            quality=qualities[index] if qualities is not None else 0.9,
            latency_ms=latency_ms,
        )
        for index, (case, cost) in enumerate(zip(cases, costs, strict=True))
    )
    return _batch(
        evaluation_id=revision,
        config_revision=revision,
        cases=cases,
        results=results[::-1] if reverse else results,
        budget_usd=budget,
    )


@pytest.mark.parametrize("second_cost_offset", [-20, 0, 40])
@pytest.mark.parametrize("failed_cost", [0, 1])
def test_cost_gates_compare_exact_limits_across_result_orders_598(
    second_cost_offset: int, failed_cost: int
) -> None:
    # Calculate expected results in integer units of 10^-18 USD.
    scale = 10**18
    tenth_dollar = scale // 10
    exact_limit = 3 * tenth_dollar
    candidate_costs = (tenth_dollar, 2 * tenth_dollar + second_cost_offset, failed_cost)
    candidate_total = sum(candidate_costs)
    accepted_count = 2

    def amount(units: int) -> float:
        value = units / scale
        assert Decimal(str(value)) * scale == units
        return value

    for budget, cost_per_outcome, total_cap in product(
        (exact_limit, exact_limit + 40),
        (exact_limit // 2, exact_limit // 2 + 20),
        (None, exact_limit, exact_limit + 40),
    ):
        baseline = _numeric_batch("v1", (0.1, 0.2, 0.0), budget=amount(budget))
        candidate = _numeric_batch(
            "v2", tuple(map(amount, candidate_costs)), budget=amount(budget)
        )
        policy = _eligible_policy(
            maximum_cost_per_accepted_outcome_usd=amount(cost_per_outcome),
            maximum_total_attempt_cost_usd=amount(total_cap) if total_cap is not None else None,
        )
        limits = {
            "candidate_budget_exceeded": budget,
            "candidate_cost_per_accepted_outcome_exceeds_maximum": cost_per_outcome * accepted_count,
            "candidate_total_attempt_cost_exceeds_maximum": total_cap,
        }
        expected = tuple(
            reason for reason, limit in limits.items() if limit is not None and candidate_total > limit
        )

        for results in permutations(candidate.results):
            comparison = compare_evaluations(
                baseline,
                _batch(
                    evaluation_id=candidate.evaluation_id,
                    config_revision=candidate.config_revision,
                    cases=candidate.cases[::-1],
                    results=results,
                    budget_usd=candidate.budget_usd,
                ),
                policy,
            )
            assert comparison.reasons == expected, (budget, cost_per_outcome, total_cap, results)
            assert comparison.eligible == (not expected)
            assert comparison.candidate.accepted_count == accepted_count
            assert comparison.candidate.total_attempt_cost_usd == candidate_total / scale
            assert comparison.candidate.cost_per_accepted_outcome_usd == candidate_total / (
                accepted_count * scale
            )


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reverse"])
@pytest.mark.parametrize("overrun", [1e-17, 5e-324], ids=["tiny", "subnormal"])
@pytest.mark.parametrize(
    "over_budget_arm,expected_reasons",
    [
        ("v1", ("baseline_budget_exceeded",)),
        (
            "v2",
            (
                "candidate_budget_exceeded",
                "candidate_cost_per_accepted_outcome_exceeds_maximum",
                "candidate_total_attempt_cost_exceeds_maximum",
            ),
        ),
    ],
    ids=["baseline", "candidate"],
)
def test_cost_gates_detect_small_overruns_in_a_fixed_50_case_batch(
    reverse: bool, overrun: float, over_budget_arm: str, expected_reasons: tuple[str, ...]
) -> None:
    # Forty outcomes pass. The last failed case adds cost to the exact one-dollar total.
    costs = (0.015625,) * 48 + (0.25,)
    baseline = _numeric_batch(
        "v1",
        costs + (overrun if over_budget_arm == "v1" else 0.0,),
        accepted_count=40,
        budget=1.0,
        reverse=reverse,
    )
    candidate = _numeric_batch(
        "v2",
        costs + (overrun if over_budget_arm == "v2" else 0.0,),
        accepted_count=40,
        budget=1.0,
        reverse=reverse,
    )
    policy = _eligible_policy(
        minimum_sample_count=50,
        maximum_cost_per_accepted_outcome_usd=0.025,
        maximum_total_attempt_cost_usd=1.0,
    )

    comparison = compare_evaluations(baseline, candidate, policy)

    assert comparison.reasons == expected_reasons
    assert comparison.eligible is False


@pytest.mark.parametrize(
    "profiles,minimum",
    [
        pytest.param((("0.1", "0.2"), ("0.15", "0.15"), ("0.14", "0.15")), "0.15", id="decimal"),
        pytest.param((("1", "1"), ("1", "0.9999999999999999")), "1", id="rounded"),
    ],
)
def test_quality_gates_compare_exact_means_before_display_rounding_598(
    profiles: tuple[tuple[str, str], ...], minimum: str
) -> None:
    minimum_quality = Decimal(minimum)
    policy = _eligible_policy(minimum_candidate_accepted_quality=float(minimum_quality))
    for base_values, candidate_values in product(profiles, repeat=2):
        baseline_mean = sum(map(Decimal, base_values)) / 2
        candidate_mean = sum(map(Decimal, candidate_values)) / 2
        expected = tuple(
            reason for reason, fails in (
                ("candidate_quality_regression", candidate_mean < baseline_mean),
                ("candidate_quality_below_minimum", candidate_mean < minimum_quality),
            )
            if fails
        )

        comparison = compare_evaluations(
            _numeric_batch("v1", qualities=tuple(map(float, base_values))),
            _numeric_batch("v2", qualities=tuple(map(float, candidate_values))),
            policy,
        )

        assert comparison.reasons == expected, (base_values, candidate_values)
        assert comparison.eligible == (not expected)
        assert comparison.baseline.mean_accepted_quality == float(baseline_mean)
        assert comparison.candidate.mean_accepted_quality == float(candidate_mean)


def test_mean_latency_of_large_finite_values_remains_finite() -> None:
    comparison = compare_evaluations(
        _numeric_batch("v1", latency_ms=1e308),
        _numeric_batch("v2", latency_ms=1e308),
        _eligible_policy(),
    )
    assert comparison.baseline.mean_latency_ms == 1e308
    assert comparison.candidate.mean_latency_ms == 1e308
