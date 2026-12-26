"""Call hold receipts and settlement rules."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from ..models import BudgetUsage
from .budget_amount import BudgetAmount


class BudgetHoldConflict(ValueError):
    """The attempt already exists or has a different terminal outcome."""


class BudgetHoldNotFound(LookupError):
    """The company does not own the specified attempt."""


@dataclass(frozen=True, slots=True)
class BudgetHold:
    """Immutable snapshot of a persisted budget hold."""

    attempt_id: str
    company_id: str
    budget_id: str
    estimated_cost_usd: float
    model: str
    source_agent_id: str
    run_id: str | None
    trace_id: str | None
    created_at: datetime
    state: Literal["open", "charged", "released"] = "open"
    usage_id: str | None = None


@dataclass(frozen=True, slots=True)
class BudgetSettlement:
    """The terminal receipt and whether this command applied the transition."""

    hold: BudgetHold
    usage: BudgetUsage | None
    applied: bool


@dataclass(frozen=True, slots=True)
class BudgetHoldReconciliation:
    """Private facts for a verified operator settlement."""

    operator_id: str
    reason: str
    evidence_ref: str

    @classmethod
    def from_settlement(
        cls,
        *,
        operator_id: str | None,
        reason: str | None,
        evidence_ref: str | None,
        dispatcher_stopped: bool,
        cost_usd: float | None,
        cost_is_estimate: bool,
    ) -> "BudgetHoldReconciliation | None":
        if operator_id is None and reason is None and evidence_ref is None:
            if cost_usd is None or dispatcher_stopped is not False:
                raise ValueError("budget_hold_operator_required")
            return None

        if (
            not isinstance(operator_id, str)
            or not operator_id.strip()
            or operator_id.strip() != operator_id
            or len(operator_id) > 128
            or not isinstance(reason, str)
            or not reason.strip()
            or not isinstance(evidence_ref, str)
            or not evidence_ref.strip()
            or dispatcher_stopped is not True
            or cost_is_estimate
        ):
            raise ValueError("budget_hold_invalid_reconciliation")
        if any("\x00" in field for field in (operator_id, reason, evidence_ref)):
            raise ValueError("budget_hold_invalid_reconciliation")
        return cls(operator_id, reason, evidence_ref)


def budget_hold_amount(value: float) -> BudgetAmount:
    """Validate an amount before it can enter the binary64 ledger."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("budget_hold_invalid_amount")
    amount = BudgetAmount.non_negative_usd(value)
    if BudgetAmount.non_negative_usd(amount.as_float()) != amount:
        raise ValueError("budget_hold_unsupported_amount")
    return amount


def validate_budget_hold_token_count(value: int) -> None:
    """Validate a token count against the ledger's integer column."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**31:
        raise ValueError("budget_hold_invalid_tokens")
