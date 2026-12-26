# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Unit tests for the couple Social Security claiming-age optimizer."""

from __future__ import annotations

import pytest

from nexus_core.disclaimers import MC_DISCLAIMER
from nexus_core.engine.planning.social_security_couple import (
    _evaluate_pair,
    optimize_couple_social_security,
    survivor_reduction_factor,
)


def test_survivor_reduction_factor_bounds() -> None:
    assert survivor_reduction_factor(survivor_age=60, survivor_fra_age=67) == pytest.approx(0.715)
    assert survivor_reduction_factor(survivor_age=67, survivor_fra_age=67) == 1.0
    assert survivor_reduction_factor(survivor_age=70, survivor_fra_age=67) == 1.0
    mid = survivor_reduction_factor(survivor_age=63, survivor_fra_age=67)
    assert 0.715 < mid < 1.0


def test_single_earner_uses_spousal_excess_and_prefers_primary_delay() -> None:
    result = optimize_couple_social_security(
        primary_pia_monthly=3200.0,
        spouse_pia_monthly=0.0,
        primary_life_expectancy=82,
        spouse_life_expectancy=92,
    )
    assert result["allPairsCount"] == 81
    assert result["disclaimer"] == MC_DISCLAIMER
    opt = result["optimal"]
    # Higher earner delays to lock in larger survivor benefit for longer-lived spouse.
    assert opt["primaryClaimAge"] == 70
    assert opt["spousalExcessLifetimeBenefit"] > 0.0
    assert opt["survivorLifetimeBenefit"] > 0.0


def test_no_spousal_excess_when_lower_pia_exceeds_half_higher() -> None:
    result = optimize_couple_social_security(
        primary_pia_monthly=3000.0,
        spouse_pia_monthly=2000.0,
        primary_life_expectancy=85,
        spouse_life_expectancy=85,
    )
    assert result["optimal"]["spousalExcessLifetimeBenefit"] == 0.0


def test_swap_symmetry_for_optimal_total() -> None:
    a = optimize_couple_social_security(
        primary_pia_monthly=2800.0,
        spouse_pia_monthly=1100.0,
        primary_life_expectancy=84,
        spouse_life_expectancy=90,
    )
    b = optimize_couple_social_security(
        primary_pia_monthly=1100.0,
        spouse_pia_monthly=2800.0,
        primary_life_expectancy=90,
        spouse_life_expectancy=84,
    )
    assert a["optimal"]["totalLifetimeBenefit"] == pytest.approx(
        b["optimal"]["totalLifetimeBenefit"], abs=0.01
    )
    assert a["optimal"]["primaryClaimAge"] == b["optimal"]["spouseClaimAge"]
    assert a["optimal"]["spouseClaimAge"] == b["optimal"]["primaryClaimAge"]


@pytest.mark.parametrize(
    ("claim", "death", "last_age", "expected"),
    [
        # At 63, min(2000 * (1 - .285 * 4/7), max(1400, .825 * 2000)) = 1650.
        (62, 62, 63, 12 * 1650),
        # At 64, 1 - .285 * 3/7 rounds to .877857. Keep it through 85 (22 years).
        (67, 63, 85, 22 * 12 * 2000 * 0.877857),
        # Death at 68 earns one year of credits before filing: 2000 * 1.08 = 2160.
        (70, 68, 69, 12 * 2160),
        # Ages 68-70: the 82.5% floor exceeds the age-62 benefit of 70% of PIA.
        (62, 67, 70, 3 * 12 * 0.825 * 2000),
    ],
)
def test_survivor_lifetime(claim: int, death: int, last_age: int, expected: float) -> None:
    score = _evaluate_pair(
        primary_pia=2000,
        spouse_pia=0,
        primary_claim_age=claim,
        spouse_claim_age=62,
        primary_fra_age=67,
        spouse_fra_age=67,
        primary_life_expectancy=death,
        spouse_life_expectancy=last_age,
        spousal_rate=0.5,
        discount_rate=0,
        start_age=62,
    )
    assert score.survivor_lifetime_benefit == pytest.approx(expected, abs=0.01)


def test_delayed_credits_offset_spousal_excess() -> None:
    score = _evaluate_pair(
        primary_pia=3000,
        spouse_pia=1000,
        primary_claim_age=67,
        spouse_claim_age=70,
        primary_fra_age=67,
        spouse_fra_age=67,
        primary_life_expectancy=70,
        spouse_life_expectancy=70,
        spousal_rate=0.5,
        discount_rate=0,
        start_age=62,
    )
    # Only age 70 overlaps: .5 * 3000 - 1000 * (1 + 3 * .08) = 260 per month.
    assert score.spousal_excess_lifetime_benefit == pytest.approx(12 * 260)


@pytest.mark.parametrize("pia", [float("nan"), float("inf"), -float("inf")])
def test_nonfinite_pia(pia: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        optimize_couple_social_security(
            primary_pia_monthly=pia,
            spouse_pia_monthly=1000,
            primary_life_expectancy=85,
            spouse_life_expectancy=85,
        )


@pytest.mark.parametrize("age", [None, 85.5])
def test_invalid_life_expectancy(age: int | None) -> None:
    with pytest.raises(ValueError, match="life expectancies"):
        optimize_couple_social_security(
            primary_pia_monthly=2000,
            spouse_pia_monthly=1000,
            primary_life_expectancy=85,
            spouse_life_expectancy=age,
        )


def test_optimal_unclaimed_benefit_is_disclosed() -> None:
    result = optimize_couple_social_security(
        primary_pia_monthly=2000,
        spouse_pia_monthly=0,
        primary_life_expectancy=64,
        spouse_life_expectancy=100,
    )
    # First unclaimed age = 64 + 1. Survivor alone receives 36 years from age 65.
    assert result["optimal"]["primaryClaimAge"] == 65
    assert any("primary does not live to claim" in note for note in result["assumptions"])
    # 1 - .285 * 2/7 rounds to .918571.
    assert result["optimal"]["totalLifetimeBenefit"] == round(36 * 12 * 2000 * 0.918571, 2)


def test_validation_rejects_bad_inputs() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        optimize_couple_social_security(
            primary_pia_monthly=-10.0,
            spouse_pia_monthly=1000.0,
            primary_life_expectancy=85,
            spouse_life_expectancy=85,
        )
    with pytest.raises(ValueError, match="at least one"):
        optimize_couple_social_security(
            primary_pia_monthly=0.0,
            spouse_pia_monthly=0.0,
            primary_life_expectancy=85,
            spouse_life_expectancy=85,
        )
    with pytest.raises(ValueError, match="life expectancies"):
        optimize_couple_social_security(
            primary_pia_monthly=2000.0,
            spouse_pia_monthly=1000.0,
            primary_life_expectancy=60,
            spouse_life_expectancy=85,
        )
    with pytest.raises(ValueError, match="discount_rate"):
        optimize_couple_social_security(
            primary_pia_monthly=2000.0,
            spouse_pia_monthly=1000.0,
            primary_life_expectancy=85,
            spouse_life_expectancy=85,
            discount_rate=0.5,
        )
