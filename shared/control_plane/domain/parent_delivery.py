"""Identity and evidence rules for native parent delivery."""

import re
from typing import Any

from shared.control_plane.models import AgentRun
from shared.schemas.event import EventTypes
from shared.schemas.native_delivery import NativeChildProjection

from .execution_policy import ExecutionDenied

DELIVERY_TRIGGER = "native_parent_delivery"
DELIVERY_AGENT = "pjm-agent"
DELIVERY_ACTION = "native_delivery_release"


def output_of(run: AgentRun) -> dict[str, Any]:
    return (run.output_events or [{}])[-1].get("payload", {}).get("output", {})


def _intake_object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ExecutionDenied("delivery_intake_run_mismatch", 404)
    return value


def verify_intake(run: AgentRun, *, company_id: str, goal_id: str, work_item_id: str) -> dict:
    identity = {
        "company_id": company_id,
        "goal_id": goal_id,
        "work_item_id": work_item_id,
        "run_id": run.run_id,
        "agent_id": "requirement-manager",
    }
    input_event = _intake_object(run.input_event)
    input_payload = _intake_object(input_event.get("payload"))
    input_data = _intake_object(input_payload.get("input"))
    event = _intake_object(run.output_events[-1] if run.output_events else None)
    output_payload = _intake_object(event.get("payload"))
    result = _intake_object(output_payload.get("output"))
    response = _intake_object(result.get("response"))
    receipt = _intake_object(response.get("executor_receipt"))
    digest = result.get("native_request_hash")
    if (
        run.status != "succeeded"
        or run.agent_id != "requirement-manager"
        or run.company_id != company_id
        or run.work_item_id != work_item_id
        or run.goal_id != goal_id
        or not run.trace_id
        or input_event.get("event_type") != EventTypes.AGENT_WAKEUP_REQUESTED
        or input_payload.get("trigger") != "work_item_run"
        or input_data.get("action") != "ingest"
        or event.get("event_type") != EventTypes.AGENT_WAKEUP_COMPLETED
        or event.get("source_agent") != "requirement-manager"
        or output_payload.get("status") != "succeeded"
        or result.get("status") != "recorded"
        or result.get("adapter") != "http"
        or not isinstance(digest, str)
        or not re.fullmatch(r"[a-f0-9]{64}", digest)
        or receipt.get("request_hash") != digest
        or receipt.get("trace_id") != run.trace_id
        or receipt.get("runtime_id") != "requirement-manager"
        or any(
            record.get(key) != value
            for record in (input_payload, output_payload, receipt)
            for key, value in identity.items()
        )
    ):
        raise ExecutionDenied("delivery_intake_run_mismatch", 404)
    return {
        "native_intake": {"control_plane_run_id": run.run_id, "native_request_hash": digest},
        "trace_id": run.trace_id,
        "company_id": company_id,
        "goal_id": goal_id,
        "work_item_id": work_item_id,
    }


def all_children_pass(children: list[NativeChildProjection]) -> bool:
    if not children:
        return False
    task_ids = set()
    workflows = set()
    qa_runs = set()
    qa_triggers = set()
    for child in children:
        receipt = child.qa_receipt
        if (
            child.status != "completed"
            or not child.task_id
            or not child.workflow_id
            or child.forge_source_provenance != "unverified"
            or receipt is None
            or receipt.verdict != "PASS"
        ):
            return False
        source = receipt.source_evidence
        if (
            receipt.gitlab_project_id != source.gitlab_project_id
            or receipt.mr_iid != source.mr_iid
            or (receipt.commit_sha is not None and receipt.commit_sha != source.head_sha)
            or child.task_id in task_ids
            or child.workflow_id in workflows
            or receipt.run_id.upper() in qa_runs
            or source.qa_trigger_event_id in qa_triggers
        ):
            return False
        task_ids.add(child.task_id)
        workflows.add(child.workflow_id)
        qa_runs.add(receipt.run_id.upper())
        qa_triggers.add(source.qa_trigger_event_id)
    return True
