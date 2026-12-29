"""Ports for control-plane agent registry persistence."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol

from shared.core.identifiers import AgentRoleId, CompanyId

from .company_ports import ControlPlaneCompanySetupStore
from .models import AgentRole, AuditEvent


class AgentRoleChangedError(Exception):
    """The persisted role no longer matches an editor's snapshot."""


class ControlPlaneAgentRegistryStore(ControlPlaneCompanySetupStore, Protocol):
    """Persistence operations required by agent registry use cases."""

    async def create_agent_role(self, role: AgentRole) -> AgentRole:
        """Create a new agent role definition."""

    async def get_agent_role(
        self,
        *,
        company_id: CompanyId,
        agent_id: AgentRoleId,
    ) -> AgentRole | None:
        """Return one agent role definition."""

    async def list_agent_roles(
        self,
        *,
        company_id: CompanyId,
        status: str | None = None,
        agent_kind: str | None = None,
        interaction_mode: str | None = None,
        adapter_type: str | None = None,
        search: str | None = None,
        limit: int = 100,
    ) -> list[AgentRole]:
        """Return agent role definitions for one company."""

    async def update_agent_role(
        self,
        *,
        company_id: CompanyId,
        agent_id: AgentRoleId,
        values: dict[str, Any],
        expected_updated_at: datetime | None = None,
    ) -> AgentRole | None:
        """Update one agent role definition."""

    async def update_agent_role_status(
        self,
        *,
        company_id: CompanyId,
        agent_id: AgentRoleId,
        status: str,
        expected_updated_at: datetime | None = None,
    ) -> AgentRole | None:
        """Update one agent role status."""

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        """Append a control-plane audit event."""
