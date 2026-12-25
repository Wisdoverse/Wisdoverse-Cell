"""PMAgent API Schemas"""

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from shared.schemas.native_delivery import BoundedId, Digest, EventId, WorkPackageNumber


class PMConfigResponse(BaseModel):
    members: list[dict[str, Any]] = []
    projects: list[dict[str, Any]] = []
    rules: dict[str, str] | list = {}


class ConfigRefreshResponse(BaseModel):
    status: str = "refreshed"


class AlertItem(BaseModel):
    type: str
    task: str = ""
    message: str
    severity: str


class AlertListResponse(BaseModel):
    total: int = 0
    alerts: list[AlertItem] = []


class HealthResponse(BaseModel):
    status: str
    agent: str


class ReadinessResponse(BaseModel):
    status: str
    checks: dict[str, bool]


class DecomposeStatusResponse(BaseModel):
    wp_id: int
    project_id: int
    status: str
    assignee_id: Optional[int] = None
    decompose_result: Optional[dict[str, Any]] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    approved_by: Optional[str] = None


class DecomposeActionRequest(BaseModel):
    operator: str = ""
    proposal_id: str | None = None
    reason: str = ""


class DecomposeActionResponse(BaseModel):
    success: bool
    wp_id: int
    action: str
    message: str = ""
    subject: str = ""
    story_count: int = 0
    task_count: int = 0


class NativeDeliverySelectors(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company_id: BoundedId
    goal_id: BoundedId
    work_item_id: BoundedId
    intake_run_id: BoundedId
    delivery_run_id: BoundedId | None = None


class NativeDeliveryReleaseRequest(NativeDeliverySelectors):
    delivery_run_id: BoundedId
    wbs_approval_id: BoundedId


class NativeDeliveryResponse(BaseModel):
    status: Literal[
        "pending_approval",
        "ready_for_release",
        "writing",
        "released",
        "rejected",
        "reconciliation_required",
    ]
    delivery_context: dict[str, Any]
    parent_wp_id: WorkPackageNumber
    wbs_approval_id: BoundedId | None
    dev_handoff_event_id: EventId | None
    child_wp_ids: list[WorkPackageNumber]
    child_task_hashes: dict[str, Digest] = Field(default_factory=dict)
