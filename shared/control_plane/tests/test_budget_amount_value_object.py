"""Unit tests for budget value objects."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from decimal import Decimal
from fractions import Fraction
from sys import float_info

import pytest

from shared.control_plane.domain.budget_amount import BudgetAmount, BudgetWarningThreshold


def test_budget_amount_is_immutable_value_object() -> None:
    amount = BudgetAmount.non_negative_usd(1.25)
    same_value = BudgetAmount.non_negative_usd(1.25)

    assert amount == same_value
    assert amount.as_float() == 1.25
    with pytest.raises(FrozenInstanceError):
        amount.usd = 2.0  # type: ignore[misc]


def test_budget_amount_requires_non_negative_finite_value() -> None:
    assert BudgetAmount.zero().as_float() == 0.0
    assert BudgetAmount.positive_usd(0.01).as_float() == 0.01

    with pytest.raises(ValueError, match="non-negative"):
        BudgetAmount.non_negative_usd(-0.01)
    with pytest.raises(ValueError, match="positive"):
        BudgetAmount.positive_usd(0)
    with pytest.raises(ValueError, match="finite"):
        BudgetAmount.non_negative_usd(float("inf"))
    with pytest.raises(ValueError, match="finite"):
        BudgetAmount.non_negative_usd(float("nan"))


def test_budget_amount_adds_and_compares_totals() -> None:
    current = BudgetAmount.non_negative_usd(8)
    estimate = BudgetAmount.non_negative_usd(3)
    limit = BudgetAmount.positive_usd(10)

    assert current.plus(estimate).as_float() == 11
    assert current.plus(estimate).exceeds(limit)


def test_budget_amount_adds_canonical_decimal_costs() -> None:
    current = BudgetAmount.non_negative_usd(0.1)
    estimate = BudgetAmount.non_negative_usd(0.2)
    limit = BudgetAmount.positive_usd(0.3)

    assert current.plus(estimate) == limit


@pytest.mark.parametrize("balance", [0.1, 1.0, 1e30, float_info.max])
@pytest.mark.parametrize("cost", [5e-324, float_info.min, 1e-100, 1e-18])
def test_budget_counts_charges_below_display_precision_557(balance: float, cost: float) -> None:
    limit = BudgetAmount.positive_usd(balance)
    estimate = BudgetAmount.non_negative_usd(cost)
    total = limit.plus(estimate)

    assert BudgetAmount.non_negative_usd(Decimal(str(cost))).as_float() == cost
    assert Decimal(str(estimate.as_float())) == estimate.usd
    assert Fraction(total.usd) == Fraction(str(balance)) + Fraction(str(cost))
    assert total == estimate.plus(limit)
    assert total.as_float() == balance
    assert total.exceeds(limit)


def test_budget_amount_rejects_positive_decimal_projected_to_zero() -> None:
    with pytest.raises(ValueError, match="finite"):
        BudgetAmount.positive_usd(Decimal("1e-400")).as_float()


def test_budget_amount_rejects_float_projection_to_infinity() -> None:
    with pytest.raises(ValueError, match="finite"):
        BudgetAmount.non_negative_usd(Decimal("1e400")).as_float()


def test_budget_warning_threshold_is_immutable_ratio() -> None:
    threshold = BudgetWarningThreshold.from_ratio(0.8)

    assert threshold.as_float() == 0.8
    with pytest.raises(FrozenInstanceError):
        threshold.ratio = 0.7  # type: ignore[misc]
    with pytest.raises(ValueError, match="within"):
        BudgetWarningThreshold.from_ratio(0)
    with pytest.raises(ValueError, match="within"):
        BudgetWarningThreshold.from_ratio(1.01)
    with pytest.raises(ValueError, match="finite"):
        BudgetWarningThreshold.from_ratio(float("nan"))
