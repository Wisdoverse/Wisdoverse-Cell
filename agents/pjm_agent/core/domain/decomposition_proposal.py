"""Immutable evidence for a legacy decomposition review."""

from collections.abc import Mapping
from uuid import uuid4

from .decomposition_policy import (
    PRIVATE_RETRY_KEYS,
    RETRY_CLOSED_APPROVAL_ID,
    RETRY_EVENT_ID,
    RETRY_PROPOSAL,
    RETRY_SCOPE,
)
from .native_delivery import wbs_approval_resources

RETRY_CONTEXT_KEYS = ("requirement_id", "requirement_hash", "goal_id", "work_item_id")
_NATIVE_MARKERS = frozenset({
    "native_write_target",
    "native_wbs_review_version",
    "native_delivery_claim",
    "native_delivery_release",
    "native_write",
})


def has_native_decomposition_evidence(result: dict, context: dict) -> bool:
    return "native_intake" in context or not _NATIVE_MARKERS.isdisjoint(result)


def legacy_retry_scope(company_id: str, write_target: str, requires_approval: bool) -> dict:
    return {
        "company_id": company_id,
        "write_target": write_target,
        "requires_approval": requires_approval,
    }


def legacy_delivery_scope_valid(
    company_id: object, goal_id: object, work_item_id: object, trace_id: object, *, run_id: object = None,
) -> bool:
    return all(
        value is None or (isinstance(value, str) and 0 < len(value) <= 48 and value == value.strip())
        for value in (company_id, goal_id, work_item_id, run_id)
    ) and (trace_id is None or (isinstance(trace_id, str) and len(trace_id) <= 64))


def legacy_delivery_trace(result: dict) -> str | None:
    context = result.get("delivery_context", {})
    if "trace_id" in context and context["trace_id"] in (None, ""):
        return context["trace_id"]
    return result.get("proposal_trace_id") or context.get("trace_id")


def legacy_retry_scope_matches(
    result: dict,
    *,
    company_id: str,
    write_target: str,
    requires_approval: bool,
    project_id: int,
    wp_id: int,
    assignee_id: int | None,
    event_id: str | None = None,
    payload: Mapping[str, object] | None = None,
    trace_id: str | None = None,
) -> bool:
    """Check saved scope before reserving or delivering a legacy retry."""
    context = result.get("delivery_context", {})
    scope = result.get("proposal_scope", {})
    lineage = result.get("proposal_lineage", {})
    if not all(isinstance(value, dict) for value in (context, scope, lineage)):
        return False

    if not company_id or not write_target.strip() or type(requires_approval) is not bool:
        return False
    if RETRY_CLOSED_APPROVAL_ID in result:
        approval_id = result[RETRY_CLOSED_APPROVAL_ID]
        if not requires_approval or not isinstance(approval_id, str) or not approval_id.strip():
            return False
    if event_id is not None or RETRY_CLOSED_APPROVAL_ID in result:
        saved_scope = result.get(RETRY_SCOPE)
        if (
            not isinstance(saved_scope, dict)
            or saved_scope != legacy_retry_scope(company_id, write_target, requires_approval)
            or type(saved_scope.get("requires_approval")) is not bool
        ):
            return False
    elif RETRY_SCOPE in result:
        return False

    record_scope = {"wp_id": wp_id, "project_id": project_id, "assignee_id": assignee_id}
    proposal_trace = result.get("proposal_trace_id")
    context_trace = context.get("trace_id")
    if (
        not legacy_delivery_scope_valid(
            company_id, lineage.get("goal_id"), lineage.get("work_item_id"), proposal_trace, run_id=lineage.get("run_id"),
        )
        or not legacy_delivery_scope_valid(
            context.get("company_id"), context.get("goal_id"), context.get("work_item_id"), context_trace,
        )
        or has_native_decomposition_evidence(result, context)
        or "openproject_write" in result
        or result.get(RETRY_EVENT_ID) != event_id
        or (event_id is None and (RETRY_EVENT_ID in result or RETRY_PROPOSAL in result))
        or context.get("company_id") not in (None, company_id)
        or (
            "proposal_requires_approval" in result
            and result["proposal_requires_approval"] is not requires_approval
        )
        or any(
            key in scope and (scope[key] != value or type(scope[key]) is not type(value))
            for key, value in {
                **record_scope, "company_id": company_id, "write_target": write_target,
            }.items()
        )
        # Approval lineage can also come from the run context.
        or any(
            key in lineage and context.get(key) is not None and lineage[key] != context[key]
            for key in ("goal_id", "work_item_id")
        )
        # An empty event trace can leave the approval bound to the run trace.
        or (
            proposal_trace is not None and context_trace is not None and proposal_trace != context_trace
            and (context_trace != "" or not lineage.get("run_id"))
        )
    ):
        return False
    return payload is None or (
        payload.get("native_intake") is None
        and payload.get("company_id") == company_id
        and all(
            payload.get(key) == value and type(payload.get(key)) is type(value)
            for key, value in record_scope.items()
        )
        and all(payload.get(key) == context.get(key) for key in RETRY_CONTEXT_KEYS)
        and trace_id == legacy_delivery_trace(result)
    )


def legacy_proposal_scope(
    company_id: str, project_id: int, wp_id: int, assignee_id: int | None, write_target: str
) -> dict:
    return {
        "company_id": company_id,
        "project_id": project_id,
        "wp_id": wp_id,
        "assignee_id": assignee_id,
        "write_target": write_target,
    }


def legacy_proposal_resources(project_id: int, wp_id: int, result: dict) -> list[str]:
    evidence = {
        key: value
        for key, value in result.items()
        if key not in {
            "approval_requested_at",
            "control_plane_approval_id",
            "openproject_write",
            "proposal_resources",
            RETRY_EVENT_ID,
            *PRIVATE_RETRY_KEYS,
        }
    }
    return wbs_approval_resources(project_id, wp_id, {"proposal": evidence})


def bind_legacy_proposal(
    result: dict,
    *,
    company_id: str,
    project_id: int,
    wp_id: int,
    assignee_id: int | None,
    write_target: str,
    trace_id: str | None,
    requires_approval: bool,
    run_id: str | None,
    goal_id: str | None,
    work_item_id: str | None,
) -> None:
    result.update(
        proposal_id=uuid4().hex,
        proposal_scope=legacy_proposal_scope(company_id, project_id, wp_id, assignee_id, write_target),
        proposal_trace_id=trace_id,
        proposal_requires_approval=requires_approval,
        proposal_lineage={"run_id": run_id, "goal_id": goal_id, "work_item_id": work_item_id},
    )
    result["proposal_resources"] = legacy_proposal_resources(project_id, wp_id, result)
