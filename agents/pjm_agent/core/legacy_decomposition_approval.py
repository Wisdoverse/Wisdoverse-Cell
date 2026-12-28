"""Checks shared by legacy proposal decisions and review refresh."""

from pydantic import TypeAdapter

from shared.control_plane.models import ApprovalCategory, ApprovalRequest

from .decomposition_ports import DecompositionSnapshot

_APPROVAL_TRACE = TypeAdapter(str | None, config=ApprovalRequest.model_config)


def legacy_approval_trace_matches(actual: str | None, expected: object) -> bool:
    """Compare the receipt with the trace as stored by ApprovalRequest."""
    return (
        (expected is None or isinstance(expected, str))
        and actual == _APPROVAL_TRACE.validate_python(expected)
    )


def legacy_approval_matches(
    approval: ApprovalRequest,
    snapshot: DecompositionSnapshot,
    company_id: str,
    resources: list[str],
) -> bool:
    return (
        approval.approval_id == snapshot.decompose_result.get("control_plane_approval_id")
        and approval.company_id == company_id
        and approval.source_agent_id == "pjm-agent"
        and approval.requested_by == "agent:pjm-agent"
        and approval.category == ApprovalCategory.CUSTOMER
        and approval.proposed_action == f"Write approved decomposition for OP WP#{snapshot.wp_id}"
        and approval.affected_resources == resources
    )
