"""Business acceptance is a reviewed artifact bound to a successful real run."""

from __future__ import annotations

from typing import Any

from ..models import ArtifactType, WorkItemStatus
from .execution_policy import ExecutionDenied
from .parent_delivery import DELIVERY_AGENT, DELIVERY_TRIGGER
from .work_item import is_work_item_close_status


def _has_executor_evidence(output: dict[str, Any]) -> bool:
    summary = output.get("summary")
    response = output.get("response")
    references = output.get("artifact_references")
    return (
        (isinstance(summary, str) and bool(summary.strip()))
        or (isinstance(response, dict) and bool(response))
        or (
            isinstance(references, list)
            and any(isinstance(reference, str) and reference.strip() for reference in references)
        )
    )


def validate_outcome(
    work: Any, run: Any, artifact: Any, *, reason: str, verdict: str, replay: bool = False
) -> None:
    if verdict not in {"accepted", "rejected"} or not reason.strip():
        raise ExecutionDenied("acceptance_reason_and_verdict_required", 400)
    closed = not replay and is_work_item_close_status(work.status)
    # Keep evidence errors ahead of the closure denial for failed work.
    if closed and work.status != WorkItemStatus.FAILED:
        raise ExecutionDenied("work_item_closed")
    if (
        artifact.company_id != work.company_id
        or artifact.work_item_id != work.work_item_id
        or artifact.run_id != run.run_id
        or run.work_item_id != work.work_item_id
        or run.company_id != work.company_id
    ):
        raise ExecutionDenied("acceptance_evidence_link_mismatch", 400)
    if run.status != "succeeded" or not artifact.content_hash:
        raise ExecutionDenied("acceptance_successful_evidence_required", 400)
    payload = run.output_events[-1].get("payload") if run.output_events else None
    output = payload.get("output") if isinstance(payload, dict) else None
    if not isinstance(output, dict) or not output or output.get("status") == "recorded":
        raise ExecutionDenied("recorded_run_is_not_business_output", 400)
    # These fields identify the normalized v1 result in stored output.
    if (
        verdict == "accepted"
        and output.get("status") == "ok"
        and output.get("adapter") in ("http", "process")
        and ("cost_is_estimate" in output or "artifact_references" in output)
        and not _has_executor_evidence(output)
    ):
        raise ExecutionDenied("recorded_run_is_not_business_output", 400)

    bound = work.metadata.get("native_delivery_run_id")
    if bound:
        evidence = artifact.metadata.get("evidence")
        if (
            run.run_id != bound
            or run.agent_id != DELIVERY_AGENT
            or run.goal_id != work.goal_id
            or artifact.goal_id != work.goal_id
            or artifact.artifact_type != ArtifactType.RUN_WALKTHROUGH
            or artifact.created_by_agent_id != DELIVERY_AGENT
            or run.metadata.get("native_delivery_evidence_artifact_id") != artifact.artifact_id
            or output.get("status") != "delivered"
            or not isinstance(evidence, dict)
            or evidence.get("trigger") != DELIVERY_TRIGGER
            or not evidence.get("input_payload_hash")
            or not evidence.get("output_payload_hash")
        ):
            raise ExecutionDenied("native_delivery_artifact_required", 409)

    if closed:
        raise ExecutionDenied("work_item_closed")
