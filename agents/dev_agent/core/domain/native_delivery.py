"""Durable identity and dispatch state for a native delivery child."""

from collections.abc import Awaitable, Callable
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from shared.schemas.native_delivery import (
    BoundedId,
    Digest,
    EventId,
    NativeChildAuthorization,
    NativeDeliveryContext,
    WorkPackageNumber,
)

NativeChildAuthority = Callable[[NativeChildAuthorization], Awaitable[bool]]

class NativeChild(NativeDeliveryContext):
    dev_handoff_event_id: EventId
    parent_wp_id: WorkPackageNumber
    child_wp_id: WorkPackageNumber


    def authorization(self, task_hash: str) -> NativeChildAuthorization:
        return NativeChildAuthorization(
            delivery_context=NativeDeliveryContext.model_validate(
                self.model_dump(include=set(NativeDeliveryContext.model_fields))
            ),
            parent_wp_id=self.parent_wp_id,
            dev_handoff_event_id=self.dev_handoff_event_id,
            child_wp_id=self.child_wp_id,
            task_hash=task_hash,
        )


class NativeChildConflict(ValueError):
    """The work package has already been claimed by another handoff."""


class NativeDispatch(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    attempt: int = Field(ge=0)
    plan_hash: Digest
    approval_id: BoundedId | None = None
    phase: Literal["ready", "creating", "created", "starting", "started"] = "ready"
    workflow_id: BoundedId | None = None
