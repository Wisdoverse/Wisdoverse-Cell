"""Shared budget guard for expensive agent and LLM work."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from shared.core.identifiers import CompanyId

from .budget_guard_ports import ControlPlaneBudgetGuardStore
from .domain.budget_amount import BudgetAmount
from .domain.budget_hold import (
    BudgetHold,
    BudgetHoldConflict,
    BudgetHoldNotFound,
    BudgetHoldReconciliation,
    BudgetSettlement,
    budget_hold_amount,
    validate_budget_hold_token_count,
)
from .domain.budget_usage import BudgetUsage as BudgetUsageAggregate
from .domain_event_audit import (
    DomainEventAuditContext,
    append_control_plane_domain_event_audits,
)
from .models import AuditEvent, BudgetPeriod, BudgetScope, BudgetUsage


class BudgetExceededError(PermissionError):
    """Raised when a planned action exceeds the active budget policy."""


@dataclass(frozen=True)
class BudgetDecision:
    allowed: bool
    budget_id: str | None
    current_cost_usd: float
    estimated_cost_usd: float
    estimated_total_usd: float
    limit_usd: float | None
    reason: str = ""


class BudgetGuard:
    """Checks and records budget usage against active budget policies."""

    def __init__(self, repo: ControlPlaneBudgetGuardStore):
        self._repo = repo

    async def check(
        self,
        *,
        company_id: str,
        scope: BudgetScope,
        period: BudgetPeriod,
        estimated_cost_usd: float,
        scope_id: str | None = None,
        model: str | None = None,
    ) -> BudgetDecision:
        estimated_cost = BudgetAmount.non_negative_usd(estimated_cost_usd)
        policy = await self._repo.get_active_budget_policy(
            company_id=CompanyId(company_id),
            scope=scope,
            period=period,
            scope_id=scope_id,
        )
        if policy is None:
            return BudgetDecision(
                allowed=True,
                budget_id=None,
                current_cost_usd=0.0,
                estimated_cost_usd=estimated_cost.as_float(),
                estimated_total_usd=estimated_cost.as_float(),
                limit_usd=None,
                reason="no_active_policy",
            )

        limit = BudgetAmount.positive_usd(policy.limit_usd)
        if model and policy.model_allowlist and model not in policy.model_allowlist:
            current = await self._repo.get_budget_usage_amount(policy.budget_id)
            return BudgetDecision(
                allowed=False,
                budget_id=policy.budget_id,
                current_cost_usd=current.as_float(),
                estimated_cost_usd=estimated_cost.as_float(),
                estimated_total_usd=estimated_cost.as_float(),
                limit_usd=limit.as_float(),
                reason="model_not_allowed",
            )

        # Read holds first so a concurrent settlement cannot disappear from both reads.
        held = await self._repo.get_outstanding_budget_amount(policy.budget_id)
        current = await self._repo.get_budget_usage_amount(policy.budget_id)
        estimated_total = current.plus(estimated_cost).plus(held)
        allowed = not estimated_total.exceeds(limit)
        return BudgetDecision(
            allowed=allowed,
            budget_id=policy.budget_id,
            current_cost_usd=current.as_float(),
            estimated_cost_usd=estimated_cost.as_float(),
            estimated_total_usd=estimated_total.as_float(),
            limit_usd=limit.as_float(),
            reason="" if allowed else "budget_exceeded",
        )

    async def ensure_allowed(self, **kwargs: Any) -> BudgetDecision:
        decision = await self.check(**kwargs)
        if not decision.allowed:
            raise BudgetExceededError(decision.reason)
        return decision

    async def reserve(
        self,
        *,
        attempt_id: str,
        company_id: str,
        source_agent_id: str,
        scope: BudgetScope,
        period: BudgetPeriod,
        estimated_cost_usd: float,
        model: str,
        scope_id: str | None = None,
        run_id: str | None = None,
        trace_id: str | None = None,
        required_budget_id: str | None = None,
    ) -> BudgetHold | None:
        """Fund one attempt in the caller's Control Plane transaction."""
        if (
            not isinstance(attempt_id, str)
            or attempt_id in {".", ".."}
            or not re.fullmatch(r"[A-Za-z0-9._~-]{1,64}", attempt_id)
        ):
            raise ValueError("budget_hold_invalid_attempt_id")
        _validate_hold_text(source_agent_id, "source_agent_id", 64)
        _validate_hold_text(model, "model", 128)
        if not _is_hold_text(company_id, 48):
            raise BudgetExceededError("budget_company_not_found")
        if run_id is not None and not _is_hold_text(run_id, 48):
            raise BudgetExceededError("budget_hold_run_invalid")
        if trace_id is not None:
            _validate_hold_text(trace_id, "trace_id", 96)
        amount = budget_hold_amount(estimated_cost_usd)
        try:
            scope = BudgetScope(scope)
            period = BudgetPeriod(period)
        except ValueError as exc:
            raise BudgetExceededError("invalid_budget_scope_or_period") from exc

        company = CompanyId(company_id)
        if not await self._repo.lock_company(company):
            raise BudgetExceededError("budget_company_not_found")
        if await self._repo.budget_hold_exists(attempt_id):
            raise BudgetHoldConflict("budget_hold_attempt_exists")

        run = None
        if run_id is not None:
            run = await self._repo.get_budget_hold_run(company, source_agent_id, run_id)
            if run is None:
                raise BudgetExceededError("budget_hold_run_invalid")

        if scope == BudgetScope.COMPANY:
            valid_scope = scope_id is None
        elif scope == BudgetScope.AGENT:
            valid_scope = scope_id == source_agent_id
        else:
            run_scope_id = None
            if run is not None:
                run_scope_id = run.goal_id if scope == BudgetScope.GOAL else run.work_item_id
            valid_scope = (
                scope_id is not None
                and _is_hold_text(scope_id, 48)
                and (run is None or scope_id == run_scope_id)
                and await self._repo.budget_scope_exists(company, scope, scope_id)
            )
        if not valid_scope:
            raise BudgetExceededError("invalid_budget_scope")

        policies = await self._repo.find_active_budget_policies(
            company_id=company, scope=scope, scope_id=scope_id, period=period
        )
        if len(policies) > 1:
            raise BudgetExceededError("multiple_active_budget_policies")
        policy = policies[0] if policies else None
        if required_budget_id is not None and (
            policy is None or required_budget_id != policy.budget_id
        ):
            raise BudgetExceededError("budget_hold_policy_changed")
        if policy is None:
            return None
        if policy.model_allowlist and model not in policy.model_allowlist:
            raise BudgetExceededError("model_not_allowed")

        held = await self._repo.get_outstanding_budget_amount(policy.budget_id)
        current = await self._repo.get_budget_usage_amount(policy.budget_id)
        limit = BudgetAmount.positive_usd(policy.limit_usd)
        if current.plus(held).plus(amount).exceeds(limit):
            raise BudgetExceededError("budget_exceeded")

        hold = BudgetHold(
            attempt_id=attempt_id,
            company_id=company_id,
            budget_id=policy.budget_id,
            estimated_cost_usd=amount.as_float(),
            model=model,
            source_agent_id=source_agent_id,
            run_id=run_id,
            trace_id=trace_id,
            created_at=datetime.now(UTC),
        )
        if not await self._repo.insert_budget_hold(hold):
            raise BudgetHoldConflict("budget_hold_attempt_exists")
        return hold

    async def settle(
        self,
        *,
        company_id: str,
        attempt_id: str,
        cost_usd: float | None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_is_estimate: bool = False,
        operator_id: str | None = None,
        reason: str | None = None,
        evidence_ref: str | None = None,
        dispatcher_stopped: bool = False,
    ) -> BudgetSettlement:
        """Apply one charge or verified release in the caller's transaction."""
        cost = budget_hold_amount(cost_usd).as_float() if cost_usd is not None else None
        validate_budget_hold_token_count(input_tokens)
        validate_budget_hold_token_count(output_tokens)
        if not isinstance(cost_is_estimate, bool):
            raise ValueError("budget_hold_invalid_cost_provenance")
        if cost is None and (input_tokens or output_tokens or cost_is_estimate):
            raise ValueError("budget_hold_release_disallows_usage")
        reconciliation = BudgetHoldReconciliation.from_settlement(
            operator_id=operator_id,
            reason=reason,
            evidence_ref=evidence_ref,
            dispatcher_stopped=dispatcher_stopped,
            cost_usd=cost,
            cost_is_estimate=cost_is_estimate,
        )

        if not _is_hold_text(company_id, 48) or not _is_hold_text(attempt_id, 64):
            raise BudgetHoldNotFound("budget_hold_not_found")
        company = CompanyId(company_id)
        if not await self._repo.lock_company(company):
            raise BudgetHoldNotFound("budget_hold_not_found")
        existing = await self._repo.get_budget_hold_for_update(company, attempt_id)
        if existing is None:
            raise BudgetHoldNotFound("budget_hold_not_found")
        hold, recorded_reconciliation = existing
        if hold.state != "open":
            usage = await self._repo.get_budget_hold_usage(hold.usage_id) if hold.usage_id else None
            recorded_facts = (
                (
                    usage.cost_usd,
                    usage.input_tokens,
                    usage.output_tokens,
                    usage.metadata["cost_is_estimate"],
                )
                if usage is not None
                else (None, 0, 0, False)
            )
            if recorded_reconciliation != reconciliation or recorded_facts != (
                cost,
                input_tokens,
                output_tokens,
                cost_is_estimate,
            ):
                raise BudgetHoldConflict("budget_hold_settlement_conflict")
            return BudgetSettlement(hold, usage, applied=False)

        usage = None
        if cost is not None:
            if hold.run_id is not None:
                run = await self._repo.get_budget_hold_run(
                    company, hold.source_agent_id, hold.run_id
                )
                if run is None:
                    raise BudgetHoldConflict("budget_hold_run_invalid")
                updated_run = await self._repo.add_agent_run_usage(
                    hold.run_id,
                    cost_usd=cost,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                )
                if updated_run is None:
                    raise BudgetHoldConflict("budget_hold_run_invalid")
            usage = await self.record_usage(
                company_id=hold.company_id,
                budget_id=hold.budget_id,
                cost_usd=cost,
                model=hold.model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                run_id=hold.run_id,
                trace_id=hold.trace_id,
                metadata={
                    "attempt_id": hold.attempt_id,
                    "source_agent_id": hold.source_agent_id,
                    "cost_is_estimate": cost_is_estimate,
                },
            )
        finished = await self._repo.finish_budget_hold(
            hold,
            usage_id=usage.usage_id if usage is not None else None,
            reconciliation=reconciliation,
        )
        if reconciliation is not None:
            await self._repo.append_audit_event(
                AuditEvent(
                    company_id=hold.company_id,
                    action="budget_hold.reconciled",
                    target_type="budget_hold",
                    target_id=hold.attempt_id,
                    actor_type="operator",
                    actor_id=reconciliation.operator_id,
                    run_id=hold.run_id,
                    trace_id=hold.trace_id,
                    detail={
                        "action": "charge" if cost is not None else "release",
                        "state": finished.state,
                        "reason": reconciliation.reason,
                        "evidence_ref": reconciliation.evidence_ref,
                        "dispatcher_stopped": True,
                        "usage_id": finished.usage_id,
                    },
                )
            )
        return BudgetSettlement(finished, usage, applied=True)

    async def list_open_holds(
        self, *, company_id: str, limit: int = 50, cursor: str | None = None
    ) -> list[BudgetHold]:
        """List open holds without changing their state."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("budget_hold_invalid_limit")
        return await self._repo.list_open_holds(CompanyId(company_id), limit, cursor=cursor)

    async def record_usage(
        self,
        *,
        company_id: str,
        budget_id: str,
        cost_usd: float,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        run_id: str | None = None,
        trace_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> BudgetUsage:
        usage = BudgetUsageAggregate.for_recording(
            BudgetUsage(
                company_id=company_id,
                budget_id=budget_id,
                cost_usd=BudgetAmount.non_negative_usd(cost_usd).as_float(),
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                run_id=run_id,
                trace_id=trace_id,
                metadata=metadata or {},
            )
        )
        recorded = await self._repo.record_budget_usage(usage.record)
        usage.record = recorded
        usage.mark_recorded()
        await append_control_plane_domain_event_audits(
            self._repo,
            usage.pull_events(),
            DomainEventAuditContext(
                actor_type="system",
                actor_id="budget_guard",
                trace_id=trace_id,
                run_id=run_id,
            ),
        )
        return recorded


def _is_hold_text(value: str, max_length: int) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= max_length
        and value == value.strip()
        and "\x00" not in value
    )


def _validate_hold_text(value: str, field: str, max_length: int) -> None:
    if not _is_hold_text(value, max_length):
        raise ValueError(f"budget_hold_invalid_{field}")


__all__ = [
    "BudgetDecision",
    "BudgetExceededError",
    "BudgetGuard",
    "BudgetHold",
    "BudgetHoldConflict",
    "BudgetHoldNotFound",
    "BudgetSettlement",
]
