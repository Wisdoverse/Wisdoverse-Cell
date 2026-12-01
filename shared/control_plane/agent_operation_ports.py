"""Ports for control-plane agent execution operations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from shared.core.identifiers import AgentRoleId, CompanyId

from .models import (
    AgentRole,
    AgentRun,
    ApprovalRequest,
    Artifact,
    AuditEvent,
    BudgetUsage,
    CompanyContext,
)


@dataclass(frozen=True, slots=True)
class HeartbeatCandidate:
    agent_id: str
    interval: Any
    latest_status: str | None
    latest_run_at: datetime | None
    recovery_run_id: str | None


class ControlPlaneAgentOperationStore(Protocol):
    """Persistence operations required by agent wakeup and scheduling."""

    async def get_company(self, company_id: CompanyId) -> CompanyContext | None:
        """Return one company context."""

    async def get_agent_role(
        self, *, company_id: CompanyId, agent_id: AgentRoleId
    ) -> AgentRole | None:
        """Return one agent role."""

    async def list_agent_roles(
        self,
        *,
        company_id: CompanyId,
        status: str | None = None,
        limit: int = 100,
    ) -> list[AgentRole]:
        """Return agent roles for one company."""

    async def list_heartbeat_candidates(
        self, *, company_id: CompanyId, cursor: str | None, limit: int
    ) -> list[HeartbeatCandidate]:
        """Return opted-in roles and their latest run, ordered by agent identifier."""

    async def get_heartbeat_roles(
        self, *, company_id: CompanyId, agent_ids: list[str]
    ) -> dict[str, AgentRole]:
        """Hydrate roles that are eligible for dispatch after the due check."""

    async def create_agent_run(self, run: AgentRun) -> AgentRun:
        """Create an agent run."""

    async def get_agent_run(self, run_id: str) -> AgentRun | None:
        """Return one agent run."""

    async def list_agent_runs(
        self,
        *,
        company_id: CompanyId,
        agent_id: str | None = None,
        limit: int = 50,
    ) -> list[AgentRun]:
        """Return agent runs for one company."""

    async def update_agent_run_status(
        self,
        run_id: str,
        status: Any,
        **values: Any,
    ) -> AgentRun | None:
        """Update an agent run status."""

    async def list_approvals(
        self,
        *,
        company_id: CompanyId,
        run_id: str | None = None,
        limit: int = 50,
    ) -> list[ApprovalRequest]:
        """Return approvals for a run."""

    async def list_budget_usage(
        self,
        *,
        company_id: CompanyId,
        run_id: str | None = None,
        limit: int = 50,
    ) -> list[BudgetUsage]:
        """Return budget usage for a run."""

    async def list_audit_events(
        self,
        *,
        company_id: CompanyId,
        run_id: str | None = None,
        limit: int = 100,
    ) -> list[AuditEvent]:
        """Return audit events for a run."""

    async def create_artifact(self, artifact: Artifact) -> Artifact:
        """Create an artifact."""

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        """Append an audit event."""
