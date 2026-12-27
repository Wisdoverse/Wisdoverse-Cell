"""Immutable evidence for a legacy decomposition review."""

from uuid import uuid4

from .decomposition_policy import RETRY_EVENT_ID, RETRY_PROPOSAL
from .native_delivery import wbs_approval_resources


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
            RETRY_PROPOSAL,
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
