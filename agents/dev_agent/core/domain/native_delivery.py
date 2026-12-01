"""Durable identity and dispatch state for a native delivery child."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from shared.schemas.native_delivery import (
    BoundedId,
    Digest,
    EventId,
    NativeDeliveryContext,
    WorkPackageNumber,
)


class NativeChild(NativeDeliveryContext):
    dev_handoff_event_id: EventId
    parent_wp_id: WorkPackageNumber
    child_wp_id: WorkPackageNumber


class NativeChildConflict(ValueError):
    """The work package has already been claimed by another handoff."""


class NativeDispatch(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    attempt: int = Field(ge=0)
    plan_hash: Digest
    approval_id: BoundedId | None = None
    phase: Literal["ready", "creating", "created", "starting", "started"] = "ready"
    workflow_id: BoundedId | None = None
