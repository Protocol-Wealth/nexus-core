# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Unit tests for household ALM resilience metrics (exact Decimal arithmetic)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from nexus_core.disclaimers import MC_DISCLAIMER
from nexus_core.engine.planning.alm import (
    fixed_burn_runway_months,
    household_alm_snapshot,
    income_shock,
    ownership_coverage_ratio,
)


def test_fixed_burn_runway_months_exact_and_zero_fixed() -> None:
    assert fixed_burn_runway_months(
        liquid_reserves="60000.00",
        monthly_fixed_obligations="5000.00",
    ) == Decimal("12.0")
    assert (
        fixed_burn_runway_months(
            liquid_reserves="10000",
            monthly_fixed_obligations="0",
        )
        is None
    )
    assert fixed_burn_runway_months(
        liquid_reserves="0",
        monthly_fixed_obligations="4200",
    ) == Decimal("0.0")


def test_ownership_coverage_ratio_exact_and_zero_fixed() -> None:
    assert ownership_coverage_ratio(
        monthly_passive_income="2500",
        monthly_fixed_obligations="5000",
    ) == Decimal("0.5000")
    assert ownership_coverage_ratio(
        monthly_passive_income="7500",
        monthly_fixed_obligations="5000",
    ) == Decimal("1.5000")
    assert (
        ownership_coverage_ratio(
            monthly_passive_income="1000",
            monthly_fixed_obligations="0",
        )
        is None
    )


def test_income_shock_parameterized_and_full_loss() -> None:
    result = income_shock(
        liquid_reserves="30000",
        monthly_fixed_obligations="6000",
        monthly_primary_earned_income="10000",
        monthly_other_earned_income="2000",
        monthly_passive_income="500",
        monthly_flexible_spending="2000",
        shock_fraction="0.33",
    )
    assert result["disclaimer"] == MC_DISCLAIMER
    assert result["monthlyPrimaryEarnedIncome"] == "10000.00"
    assert result["monthlyOtherEarnedIncome"] == "2000.00"
    assert result["monthlyPassiveIncome"] == "500.00"
    by_label = {row["label"]: row for row in result["scenarios"]}
    assert by_label["baseline"]["monthlySurplusOrDeficit"] == "4500.00"
    assert by_label["baseline"]["runwayMonths"] is None
    # 10000 * 0.67 + 2000 + 500 = 9200 -> 9200 - 8000 = +1200 surplus
    assert by_label["partial_shock"]["stressedMonthlyIncome"] == "9200.00"
    assert by_label["partial_shock"]["monthlySurplusOrDeficit"] == "1200.00"
    assert by_label["partial_shock"]["runwayMonths"] is None
    # 0 + 2000 + 500 = 2500 -> 2500 - 8000 = -5500 deficit -> 30000 / 5500 = 5.5
    assert by_label["full_loss"]["stressedMonthlyIncome"] == "2500.00"
    assert by_label["full_loss"]["monthlySurplusOrDeficit"] == "-5500.00"
    assert by_label["full_loss"]["runwayMonths"] == "5.5"


def test_income_shock_custom_fraction() -> None:
    result = income_shock(
        liquid_reserves="10000",
        monthly_fixed_obligations="5000",
        monthly_primary_earned_income="6000",
        monthly_other_earned_income=0,
        monthly_flexible_spending=0,
        monthly_passive_income=0,
        shock_fraction="0.5",
    )
    partial = result["scenarios"][1]
    assert partial["shockFraction"] == "0.5000"
    assert partial["monthlySurplusOrDeficit"] == "-2000.00"
    assert partial["runwayMonths"] == "5.0"


def test_household_alm_snapshot_assembles_all_metrics() -> None:
    snap = household_alm_snapshot(
        liquid_reserves=Decimal("45000"),
        monthly_fixed_obligations=Decimal("5000"),
        monthly_primary_earned_income=Decimal("9000"),
        monthly_other_earned_income=0,
        monthly_flexible_spending=0,
        shock_fraction="0.33",
        monthly_passive_income=Decimal("1000"),
    )
    assert snap["fixedBurnRunwayMonths"] == "9.0"
    assert snap["ownershipCoverageRatio"] == "0.2000"
    assert snap["disclaimer"] == MC_DISCLAIMER
    assert len(snap["incomeShock"]["scenarios"]) == 3


def test_rejects_floats_bools_negatives_and_out_of_range_shock() -> None:
    with pytest.raises(ValueError, match="not float"):
        fixed_burn_runway_months(liquid_reserves=100.0, monthly_fixed_obligations=50)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="not bool"):
        ownership_coverage_ratio(monthly_passive_income=True, monthly_fixed_obligations=100)
    with pytest.raises(ValueError, match="non-negative"):
        fixed_burn_runway_months(liquid_reserves="-1", monthly_fixed_obligations="100")
    with pytest.raises(ValueError, match="between 0 and 1"):
        income_shock(
            liquid_reserves="1000",
            monthly_fixed_obligations="500",
            monthly_primary_earned_income="1000",
            monthly_other_earned_income=0,
            monthly_flexible_spending=0,
            monthly_passive_income=0,
            shock_fraction="1.25",
        )


@pytest.mark.parametrize("calculate", [income_shock, household_alm_snapshot])
@pytest.mark.parametrize(
    "field",
    [
        "monthly_other_earned_income",
        "monthly_passive_income",
        "monthly_flexible_spending",
        "shock_fraction",
    ],
)
def test_shock_requires_stated_inputs(calculate, field: str) -> None:
    inputs = {
        "liquid_reserves": 0,
        "monthly_fixed_obligations": 0,
        "monthly_primary_earned_income": 0,
        "monthly_other_earned_income": 0,
        "monthly_passive_income": 0,
        "monthly_flexible_spending": 0,
        "shock_fraction": 0,
    }
    del inputs[field]
    with pytest.raises(TypeError, match=field):
        calculate(**inputs)
    for value in (None, "  "):
        with pytest.raises(ValueError, match=field):
            calculate(**inputs, **{field: value})
