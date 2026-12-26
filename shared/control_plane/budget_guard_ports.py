"""Ports for budget guard persistence."""

from __future__ import annotations

from typing import Protocol

from shared.core.identifiers import CompanyId

from .domain.budget_amount import BudgetAmount
from .domain.budget_hold import BudgetHold, BudgetHoldReconciliation
from .models import AgentRun, AuditEvent, BudgetPeriod, BudgetPolicy, BudgetScope, BudgetUsage


class BudgetHoldCursorError(ValueError):
    """The cursor does not identify a hold in the requested company."""


class ControlPlaneBudgetGuardStore(Protocol):
    """Persistence operations required by budget enforcement."""

    async def get_active_budget_policy(
        self,
        *,
        company_id: CompanyId,
        scope: BudgetScope | str,
        period: BudgetPeriod | str,
        scope_id: str | None = None,
    ) -> BudgetPolicy | None:
        """Return the active budget policy for a scope/period."""

    async def get_budget_usage_amount(self, budget_id: str) -> BudgetAmount:
        """Return all recorded spend for a budget policy."""

    async def get_outstanding_budget_amount(self, budget_id: str) -> BudgetAmount:
        """Return reserved execution and call amounts for a budget policy."""

    async def lock_company(self, company_id: CompanyId) -> bool:
        """Serialize budget commands for a company."""

    async def find_active_budget_policies(
        self,
        *,
        company_id: CompanyId,
        scope: BudgetScope,
        period: BudgetPeriod,
        scope_id: str | None,
    ) -> list[BudgetPolicy]:
        """Return up to two exact matches so admission can detect ambiguity."""

    async def budget_scope_exists(
        self, company_id: CompanyId, scope: BudgetScope, scope_id: str
    ) -> bool:
        """Check that the company owns the goal or work item."""

    async def get_budget_hold_run(
        self, company_id: CompanyId, source_agent_id: str, run_id: str
    ) -> AgentRun | None:
        """Return a run in the stated company and agent without an execution lease."""

    async def budget_hold_exists(self, attempt_id: str) -> bool:
        """Check the global attempt ID without returning another company's hold."""

    async def insert_budget_hold(self, hold: BudgetHold) -> bool:
        """Insert a fresh attempt and report whether it won the unique key."""

    async def get_budget_hold_for_update(
        self, company_id: CompanyId, attempt_id: str
    ) -> tuple[BudgetHold, BudgetHoldReconciliation | None] | None:
        """Lock and read a company's hold and its private settlement facts."""

    async def finish_budget_hold(
        self,
        hold: BudgetHold,
        *,
        usage_id: str | None,
        reconciliation: BudgetHoldReconciliation | None,
    ) -> BudgetHold:
        """Close a hold and link the charge or record its release."""

    async def get_budget_hold_usage(self, usage_id: str) -> BudgetUsage:
        """Return the usage linked to a charged hold."""

    async def list_open_holds(
        self, company_id: CompanyId, limit: int, *, cursor: str | None = None
    ) -> list[BudgetHold]:
        """Return open holds in creation order after the optional cursor."""

    async def record_budget_usage(self, usage: BudgetUsage) -> BudgetUsage:
        """Record one budget usage row."""

    async def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        """Append a control-plane audit event."""

    async def add_agent_run_usage(
        self,
        run_id: str,
        *,
        cost_usd: float,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
    ) -> AgentRun | None:
        """Add usage metrics to an agent run."""
