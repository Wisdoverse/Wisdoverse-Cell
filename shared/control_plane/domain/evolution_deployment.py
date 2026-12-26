"""Evidence and lifecycle policy for L1 releases."""

from typing import Any

from pydantic import ValidationError

from shared.evolution.evaluation_batch import EvaluationBatch, EvaluationPolicy, compare_evaluations

from .execution_policy import ExecutionDenied

TARGET_STATES = {
    "shadow": "shadow",
    "canary": "canary",
    "promote": "active",
    "rollback": "rolled_back",
}
ALLOWED_ACTIONS = {
    None: {"shadow"},
    "shadow": {"canary", "rollback"},
    "canary": {"promote", "rollback"},
    "active": {"rollback"},
    "rolled_back": set(),
}


LIVE_RELEASE_ACTIONS = {"canary", "promote"}


class InvalidLiveReleaseEvidence(ExecutionDenied):
    def __init__(self) -> None:
        super().__init__("evaluation_release_gates_failed", 403)


def validate_live_release_evidence(
    action: str,
    *,
    baseline_batch: dict[str, Any],
    candidate_batch: dict[str, Any],
    policy: dict[str, Any],
    stored_eligible: object,
) -> None:
    if action in LIVE_RELEASE_ACTIONS:
        try:
            baseline = EvaluationBatch.model_validate(baseline_batch)
            candidate = EvaluationBatch.model_validate(candidate_batch)
            evaluation_policy = EvaluationPolicy.model_validate(policy)
        except ValidationError:
            raise InvalidLiveReleaseEvidence() from None
        if (
            stored_eligible is not True
            or not compare_evaluations(baseline, candidate, evaluation_policy).eligible
        ):
            raise InvalidLiveReleaseEvidence()


def validate_release(
    *,
    tier: str,
    state: str | None,
    action: str,
    report: dict[str, Any],
    baseline_ref: str,
    candidate_ref: str,
) -> None:
    if tier != "L1":
        raise ExecutionDenied("only_l1_skill_release_supported", 400)
    if action not in ALLOWED_ACTIONS.get(state, set()):
        raise ExecutionDenied("invalid_skill_release_transition")
    if (
        report["baseline"]["config_revision"] != baseline_ref
        or report["candidate"]["config_revision"] != candidate_ref
    ):
        raise ExecutionDenied("evaluation_skill_version_mismatch", 400)
    if action in LIVE_RELEASE_ACTIONS:
        if min(report["baseline"]["sample_count"], report["candidate"]["sample_count"]) < 50:
            raise ExecutionDenied("live_release_sample_count_required", 403)
        if (
            report["candidate"]["accepted_outcome_rate"]
            < report["baseline"]["accepted_outcome_rate"]
        ):
            raise ExecutionDenied("candidate_outcome_regression", 403)
