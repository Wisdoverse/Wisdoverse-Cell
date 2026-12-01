"""Port for a verified delivery snapshot."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..models.schemas import QARunRequest


class SourceVerificationError(ValueError):
    """The delivery source cannot be evaluated under the QA policy."""


class SourceUnavailableError(SourceVerificationError):
    """The provider may supply source evidence on a future attempt."""


@dataclass(frozen=True)
class VerifiedDeliverySource:
    """Regular runtime Python files and their verified Git tree identities."""

    project_id: int
    mr_iid: int
    head_sha: str
    base_sha: str
    target: str
    files: dict[str, bytes]
    blob_ids: dict[str, str]
    inventory: tuple[str, ...]
    changed_paths: tuple[str, ...]


class QADeliverySourcePort(Protocol):
    async def read(self, request: QARunRequest, target: str) -> VerifiedDeliverySource:
        """Verify delivery scope and load the pinned runtime snapshot."""
