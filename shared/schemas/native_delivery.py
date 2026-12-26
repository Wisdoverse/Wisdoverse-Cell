"""Versioned contracts for native delivery review and child evidence."""

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from shared.core.identifiers import MAX_WORK_PACKAGE_ID

from .event_payloads import NativeIntakeProvenance

BoundedId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}$")]
WorkPackageNumber = Annotated[int, Field(gt=0, le=MAX_WORK_PACKAGE_ID)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
EventId = Annotated[str, Field(pattern=r"^evt_[0-7][0-9a-hjkmnp-tv-z]{25}$")]
HeadSha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]


def _nonblank_wbs_subject(subject: str) -> str:
    if not subject.strip():
        raise ValueError("A work package subject must contain text")
    return subject


_WbsSubject = Annotated[str, AfterValidator(_nonblank_wbs_subject)]


class NativeWbsReviewTask(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    subject: _WbsSubject = Field(max_length=200)
    estimated_hours: int = Field(ge=1, le=16)


class NativeWbsReviewStory(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    subject: _WbsSubject = Field(max_length=2000)
    estimated_hours: int = Field(ge=8, le=40, multiple_of=8)
    tasks: list[NativeWbsReviewTask] = Field(min_length=1, max_length=10)


class NativeWbsReview(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version: int = Field(ge=1, le=1)
    project_id: WorkPackageNumber
    parent_wp_id: WorkPackageNumber
    intent_hash: Digest
    stories: list[NativeWbsReviewStory] = Field(min_length=1, max_length=8)


class NativeDeliveryContext(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    company_id: BoundedId
    requirement_id: BoundedId
    requirement_hash: Digest
    goal_id: BoundedId
    work_item_id: BoundedId
    handoff_event_id: str = Field(pattern=r"^evt_(?:[0-7][0-9a-hjkmnp-tv-z]{25}|[0-9a-f]{26})$")
    native_intake: NativeIntakeProvenance
    project_id: WorkPackageNumber
    wbs_approval_id: BoundedId
    delivery_run_id: BoundedId
    trace_id: str | None = Field(default=None, pattern=r"^[!-~]{1,96}$")


class NativeChildProjectionRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    delivery_context: NativeDeliveryContext
    parent_wp_id: WorkPackageNumber
    dev_handoff_event_id: EventId
    child_wp_ids: list[WorkPackageNumber] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def validate_children(self) -> "NativeChildProjectionRequest":
        if self.parent_wp_id in self.child_wp_ids or len(set(self.child_wp_ids)) != len(self.child_wp_ids):
            raise ValueError("Child work packages must be distinct from the parent and each other")
        return self


class NativeQASourceEvidence(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    gitlab_project_id: int = Field(gt=0)
    mr_iid: int = Field(gt=0)
    head_sha: HeadSha
    qa_trigger_event_id: EventId
    runtime_target: str = Field(pattern=r"^[a-z0-9_][a-z0-9_/-]{0,127}$")
    report_sha256: Digest
    manifest_sha256: Digest
    files_checked: int = Field(gt=0, le=100_000)
    scope: Literal["runtime-python-l0"]


class NativeQAReceipt(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    run_id: str = Field(pattern=r"^[0-7][0-9A-HJKMNP-TV-Za-hjkmnp-tv-z]{25}$")
    gitlab_project_id: int = Field(gt=0)
    mr_iid: int = Field(gt=0)
    agent_name: BoundedId
    commit_sha: HeadSha | None = None
    verdict: Literal["PASS", "FAIL"]
    source_evidence: NativeQASourceEvidence


class NativeChildCost(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["unknown"] = "unknown"


NativeChildStatus = Literal[
    "pending", "planning", "awaiting_approval", "executing", "security_scanning",
    "mr_creating", "mr_created", "qa_triggered", "reviewing", "completed", "failed",
    "expired", "conflict", "reconciliation_required",
]


class NativeChildProjection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    child_wp_id: WorkPackageNumber
    status: NativeChildStatus
    task_id: BoundedId | None = None
    workflow_id: BoundedId | None = None
    qa_receipt: NativeQAReceipt | None = None
    cost: NativeChildCost = Field(default_factory=NativeChildCost)
    forge_source_provenance: Literal["unverified"] | None = None


class NativeChildProjectionResponse(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    children: list[NativeChildProjection] = Field(max_length=100)


def native_task_hash(task: dict) -> str:
    """Hash the exact JSON task body frozen by PJM."""
    import hashlib
    import json

    return hashlib.sha256(
        json.dumps(task, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    ).hexdigest()


class NativeChildAuthorization(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    delivery_context: NativeDeliveryContext
    parent_wp_id: WorkPackageNumber
    dev_handoff_event_id: EventId
    child_wp_id: WorkPackageNumber
    task_hash: Digest
