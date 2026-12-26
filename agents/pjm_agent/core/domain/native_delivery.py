"""Lineage and approval binding for a native parent work package."""

import json
from dataclasses import dataclass
from hashlib import sha256

from shared.schemas.native_delivery import NativeWbsReview

from .openproject_write import OpenProjectWritePlan

_WBS_INTENT_RESOURCE_PREFIX = "pjm:wbs:sha256:"


@dataclass(frozen=True)
class NativeDeliveryScope:
    company_id: str
    goal_id: str
    work_item_id: str
    intake_run_id: str

    def matches(self, context: dict) -> bool:
        intake = context.get("native_intake") or {}
        return (
            context.get("company_id") == self.company_id
            and context.get("goal_id") == self.goal_id
            and context.get("work_item_id") == self.work_item_id
            and intake.get("control_plane_run_id") == self.intake_run_id
        )


@dataclass(frozen=True)
class NativeDeliveryRelease:
    scope: NativeDeliveryScope
    delivery_run_id: str
    wbs_approval_id: str


class NativeDeliveryConflict(Exception):
    """The native delivery claim does not authorize the current WBS."""


def wbs_approval_resources(project_id: int, wp_id: int, result: dict) -> list[str]:
    """Bind the approval to the parent, project and exact WBS plus intake provenance."""
    evidence = {
        key: value
        for key, value in result.items()
        if key
        not in {
            "approval_requested_at",
            "control_plane_approval_id",
            "native_delivery_claim",
            "native_delivery_release",
            "native_write",
        }
    }
    digest = sha256(
        json.dumps(evidence, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    return [
        f"openproject:project:{project_id}",
        f"openproject:wp:{wp_id}",
        f"{_WBS_INTENT_RESOURCE_PREFIX}{digest}",
    ]


def native_wbs_review(
    project_id: int,
    parent_wp_id: int,
    version: object,
    intent_resource: str,
    plan: OpenProjectWritePlan,
) -> NativeWbsReview:
    """Project the ordered write operations into the operator review."""
    stories: dict[int, dict] = {}
    for position, operation in enumerate(plan.operations):
        item = {"subject": operation.subject, "estimated_hours": operation.estimated_hours}
        if operation.is_story:
            stories[position] = {**item, "tasks": []}
        elif operation.parent_position in stories:
            stories[operation.parent_position]["tasks"].append(item)
        else:
            raise ValueError("openproject_plan_invalid")
    return NativeWbsReview.model_validate(
        {
            "version": version,
            "project_id": project_id,
            "parent_wp_id": parent_wp_id,
            "intent_hash": intent_resource.removeprefix(_WBS_INTENT_RESOURCE_PREFIX),
            "stories": list(stories.values()),
        }
    )
