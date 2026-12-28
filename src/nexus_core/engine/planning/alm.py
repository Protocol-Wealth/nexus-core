# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Household ALM resilience metrics (exact Decimal arithmetic, PII-free).

Models household balance-sheet fragility when a primary salary carries fixed
obligations. Every monetary computation uses :class:`decimal.Decimal` — no
binary floating-point arithmetic is used on dollar inputs or outputs.

Metrics:
- ``fixed_burn_runway_months``: liquid and near-liquid reserves divided by
  monthly fixed obligations.
- ``income_shock``: monthly surplus/deficit and implied runway when primary
  earned income drops by a configurable fraction and by
  ``1.00`` (complete loss of primary earned income).
- ``ownership_coverage_ratio``: recurring passive/asset cash flow divided by
  monthly fixed obligations.

Educational illustration only — not investment, tax, or legal advice.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from nexus_core.disclaimers import MC_DISCLAIMER

MoneyInput = Decimal | int | str

_QUANT_DOLLAR = Decimal("0.01")
_QUANT_RATIO = Decimal("0.0001")
_QUANT_MONTHS = Decimal("0.1")
_ZERO = Decimal("0")
_ONE = Decimal("1")


def _to_decimal(value: MoneyInput, field: str) -> Decimal:
    """Convert an exact input (Decimal, int, or numeric str) to finite Decimal."""
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError(f"{field} is required")
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a Decimal, int, or numeric string, not bool")
    if isinstance(value, float):
        raise ValueError(f"{field} must be exact (Decimal, int, or str), not float")
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{field} must be a valid decimal value") from exc
    if not dec.is_finite():
        raise ValueError(f"{field} must be finite")
    return dec


def _non_negative(value: MoneyInput, field: str) -> Decimal:
    dec = _to_decimal(value, field)
    if dec < _ZERO:
        raise ValueError(f"{field} must be non-negative")
    return dec


def _fraction(value: MoneyInput, field: str) -> Decimal:
    dec = _to_decimal(value, field)
    if not _ZERO <= dec <= _ONE:
        raise ValueError(f"{field} must be between 0 and 1 inclusive")
    return dec


@dataclass(frozen=True, slots=True)
class IncomeShockScenario:
    """Result of one primary-earned-income shock scenario."""

    label: str
    shock_fraction: Decimal
    stressed_monthly_income: Decimal
    monthly_surplus_or_deficit: Decimal
    runway_months: Decimal | None

    def to_dict(self) -> dict[str, Any]:
        """Serialize with exact decimal strings so precision is preserved."""
        return {
            "label": self.label,
            "shockFraction": str(self.shock_fraction.quantize(_QUANT_RATIO, ROUND_HALF_UP)),
            "stressedMonthlyIncome": str(
                self.stressed_monthly_income.quantize(_QUANT_DOLLAR, ROUND_HALF_UP)
            ),
            "monthlySurplusOrDeficit": str(
                self.monthly_surplus_or_deficit.quantize(_QUANT_DOLLAR, ROUND_HALF_UP)
            ),
            "runwayMonths": (
                str(self.runway_months.quantize(_QUANT_MONTHS, ROUND_HALF_UP))
                if self.runway_months is not None
                else None
            ),
        }


def fixed_burn_runway_months(
    *,
    liquid_reserves: MoneyInput,
    monthly_fixed_obligations: MoneyInput,
) -> Decimal | None:
    """Months liquid reserves cover fixed obligations (``None`` when fixed cost is 0)."""
    reserves = _non_negative(liquid_reserves, "liquid_reserves")
    fixed = _non_negative(monthly_fixed_obligations, "monthly_fixed_obligations")
    if fixed == _ZERO:
        return None
    return (reserves / fixed).quantize(_QUANT_MONTHS, rounding=ROUND_HALF_UP)


def ownership_coverage_ratio(
    *,
    monthly_passive_income: MoneyInput,
    monthly_fixed_obligations: MoneyInput,
) -> Decimal | None:
    """Recurring passive/asset cash flow divided by monthly fixed obligations."""
    passive = _non_negative(monthly_passive_income, "monthly_passive_income")
    fixed = _non_negative(monthly_fixed_obligations, "monthly_fixed_obligations")
    if fixed == _ZERO:
        return None
    return (passive / fixed).quantize(_QUANT_RATIO, rounding=ROUND_HALF_UP)


def income_shock(
    *,
    liquid_reserves: MoneyInput,
    monthly_fixed_obligations: MoneyInput,
    monthly_primary_earned_income: MoneyInput,
    monthly_other_earned_income: MoneyInput,
    monthly_passive_income: MoneyInput,
    monthly_flexible_spending: MoneyInput,
    shock_fraction: MoneyInput,
) -> dict[str, Any]:
    """Compute surplus/deficit and runway under partial and full earned-income shocks.

    Args:
        liquid_reserves: Cash and near-liquid reserves available to cover deficits.
        monthly_fixed_obligations: Required monthly Fixed bucket obligations.
        monthly_primary_earned_income: Primary earner net monthly income subject to shock.
        monthly_other_earned_income: Secondary earned income unaffected by the shock.
        monthly_passive_income: Recurring passive/asset cash flow unaffected by the shock.
        monthly_flexible_spending: Monthly flexible spending included in total burn.
        shock_fraction: Fractional drop applied to primary earned income (0 to 1).

    Returns:
        Dictionary with baseline, parameterized shock, and 100% loss scenarios plus disclaimer.
    """
    reserves = _non_negative(liquid_reserves, "liquid_reserves")
    fixed = _non_negative(monthly_fixed_obligations, "monthly_fixed_obligations")
    primary = _non_negative(monthly_primary_earned_income, "monthly_primary_earned_income")
    other = _non_negative(monthly_other_earned_income, "monthly_other_earned_income")
    passive = _non_negative(monthly_passive_income, "monthly_passive_income")
    flexible = _non_negative(monthly_flexible_spending, "monthly_flexible_spending")
    drop = _fraction(shock_fraction, "shock_fraction")

    total_monthly_outflow = fixed + flexible

    def _evaluate(label: str, frac: Decimal) -> IncomeShockScenario:
        stressed_income = primary * (_ONE - frac) + other + passive
        surplus = stressed_income - total_monthly_outflow
        runway: Decimal | None = None
        if surplus < _ZERO:
            runway = (reserves / (-surplus)).quantize(_QUANT_MONTHS, rounding=ROUND_HALF_UP)
        return IncomeShockScenario(
            label=label,
            shock_fraction=frac,
            stressed_monthly_income=stressed_income,
            monthly_surplus_or_deficit=surplus,
            runway_months=runway,
        )

    scenarios = [
        _evaluate("baseline", _ZERO),
        _evaluate("partial_shock", drop),
        _evaluate("full_loss", _ONE),
    ]

    return {
        "liquidReserves": str(reserves.quantize(_QUANT_DOLLAR, ROUND_HALF_UP)),
        "monthlyFixedObligations": str(fixed.quantize(_QUANT_DOLLAR, ROUND_HALF_UP)),
        "monthlyPrimaryEarnedIncome": str(primary.quantize(_QUANT_DOLLAR, ROUND_HALF_UP)),
        "monthlyOtherEarnedIncome": str(other.quantize(_QUANT_DOLLAR, ROUND_HALF_UP)),
        "monthlyPassiveIncome": str(passive.quantize(_QUANT_DOLLAR, ROUND_HALF_UP)),
        "monthlyFlexibleSpending": str(flexible.quantize(_QUANT_DOLLAR, ROUND_HALF_UP)),
        "shockFraction": str(drop.quantize(_QUANT_RATIO, ROUND_HALF_UP)),
        "scenarios": [s.to_dict() for s in scenarios],
        "assumptions": [
            "All calculations use exact Decimal arithmetic (ROUND_HALF_UP).",
            "runwayMonths is null when monthly net cash flow is zero or positive (no reserve draw).",
            "Secondary earned income and passive income are held constant during primary-income shocks.",
        ],
        "disclaimer": MC_DISCLAIMER,
    }


def household_alm_snapshot(
    *,
    liquid_reserves: MoneyInput,
    monthly_fixed_obligations: MoneyInput,
    monthly_primary_earned_income: MoneyInput,
    monthly_other_earned_income: MoneyInput,
    monthly_passive_income: MoneyInput,
    monthly_flexible_spending: MoneyInput,
    shock_fraction: MoneyInput,
) -> dict[str, Any]:
    """Assemble the deterministic household ALM resilience packet."""
    runway = fixed_burn_runway_months(
        liquid_reserves=liquid_reserves,
        monthly_fixed_obligations=monthly_fixed_obligations,
    )
    coverage = ownership_coverage_ratio(
        monthly_passive_income=monthly_passive_income,
        monthly_fixed_obligations=monthly_fixed_obligations,
    )
    shock = income_shock(
        liquid_reserves=liquid_reserves,
        monthly_fixed_obligations=monthly_fixed_obligations,
        monthly_primary_earned_income=monthly_primary_earned_income,
        monthly_other_earned_income=monthly_other_earned_income,
        monthly_passive_income=monthly_passive_income,
        monthly_flexible_spending=monthly_flexible_spending,
        shock_fraction=shock_fraction,
    )
    return {
        "fixedBurnRunwayMonths": str(runway) if runway is not None else None,
        "ownershipCoverageRatio": str(coverage) if coverage is not None else None,
        "incomeShock": shock,
        "disclaimer": MC_DISCLAIMER,
    }


__all__ = [
    "IncomeShockScenario",
    "fixed_burn_runway_months",
    "household_alm_snapshot",
    "income_shock",
    "ownership_coverage_ratio",
]
