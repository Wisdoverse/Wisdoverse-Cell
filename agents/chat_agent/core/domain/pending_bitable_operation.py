"""A reviewed Bitable operation awaiting its owner's decision."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator

BitableOperation = Literal["create", "update"]
NonBlank = Annotated[str, StringConstraints(pattern=r"\S")]


def _contains_null(value: JsonValue) -> bool:
    if isinstance(value, dict):
        return any(_contains_null(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_null(item) for item in value)
    return value is None


class PendingBitableOperation(BaseModel):
    """Bind the owner and reviewed data to one Bitable operation."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)

    operation: BitableOperation
    proposer_id: NonBlank
    table_id: NonBlank
    approved_fields: dict[NonBlank, JsonValue] = Field(min_length=1)
    record_id: NonBlank | None = None

    @model_validator(mode="after")
    def validate_review(self) -> "PendingBitableOperation":
        """Require reviewed fields and a record only for updates."""
        if _contains_null(self.approved_fields):
            raise ValueError("Approved fields cannot contain null values")
        if self.operation == "update" and self.record_id is None:
            raise ValueError("An update requires a record ID")
        if self.operation == "create" and "record_id" in self.model_fields_set:
            raise ValueError("A create cannot include a record ID")
        return self

    def matches(self, user_id: str, operation: str) -> bool:
        """Check whether the operator can decide this proposal."""
        return self.proposer_id == user_id and self.operation == operation
