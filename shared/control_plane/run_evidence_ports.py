"""Ports for control-plane run evidence artifact creation."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from shared.core.identifiers import CompanyId

from .models import Artifact, AuditEvent


@dataclass(frozen=True, slots=True)
class RunEvidenceIds:
    approvals: list[str]
    budget_usage: list[str]
    audit_events: list[str]


class ControlPlaneRunEvidenceStore(Protocol):
    """Persistence operations required to build run evidence artifacts."""

    async def list_run_evidence_ids(
        self, *, company_id: CompanyId, run_id: str
    ) -> RunEvidenceIds:
        """Return up to 100 IDs per category from one snapshot, newest first."""

    async def create_artifact(self, artifact: Artifact) -> Artifact:
        """Create an artifact."""

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        """Append an audit event."""
