"""Budget value objects for Control Plane cost policies."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Context, Decimal, Inexact, InvalidOperation, localcontext
from math import isfinite

# Cover binary64 decimal exponents, 64-bit counts, and carry.
BUDGET_AMOUNT_CONTEXT = Context(prec=660, traps=[Inexact, InvalidOperation])


@dataclass(frozen=True, slots=True, order=True)
class BudgetAmount:
    """Immutable USD amount used by budget policies and usage records."""

    usd: Decimal

    def __init__(self, usd: float | Decimal) -> None:
        try:
            value = Decimal(str(usd)) if isinstance(usd, float) else Decimal(usd)
        except InvalidOperation as exc:
            raise ValueError("budget amount must be numeric") from exc
        if not value.is_finite():
            raise ValueError("budget amount must be finite")
        if value < 0:
            raise ValueError("budget amount must be non-negative")
        object.__setattr__(self, "usd", value)

    @classmethod
    def zero(cls) -> BudgetAmount:
        return cls(Decimal(0))

    @classmethod
    def non_negative_usd(cls, value: float | Decimal) -> BudgetAmount:
        return cls(value)

    @classmethod
    def positive_usd(cls, value: float | Decimal) -> BudgetAmount:
        amount = cls(value)
        if amount.usd <= 0:
            raise ValueError("budget amount must be positive")
        return amount

    def plus(self, other: BudgetAmount) -> BudgetAmount:
        with localcontext(BUDGET_AMOUNT_CONTEXT):
            return BudgetAmount(self.usd + other.usd)

    def exceeds(self, other: BudgetAmount) -> bool:
        return self.usd > other.usd

    def as_float(self) -> float:
        value = float(self.usd)
        if not isfinite(value) or (value == 0 and self.usd > 0):
            raise ValueError("budget amount must fit a finite float without underflow")
        return value


@dataclass(frozen=True, slots=True)
class BudgetWarningThreshold:
    """Immutable ratio used to warn before a budget is exhausted."""

    ratio: float

    def __post_init__(self) -> None:
        value = float(self.ratio)
        if not isfinite(value):
            raise ValueError("budget warning threshold must be finite")
        if value <= 0 or value > 1:
            raise ValueError("budget warning threshold must be within (0, 1]")
        object.__setattr__(self, "ratio", value)

    @classmethod
    def from_ratio(cls, value: float) -> BudgetWarningThreshold:
        return cls(value)

    def as_float(self) -> float:
        return self.ratio


__all__ = [
    "BudgetAmount",
    "BudgetWarningThreshold",
]
