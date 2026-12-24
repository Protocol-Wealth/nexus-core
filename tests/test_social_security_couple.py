# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Unit tests for the couple Social Security claiming-age optimizer."""

from __future__ import annotations

import pytest

from nexus_core.disclaimers import MC_DISCLAIMER
from nexus_core.engine.planning.social_security_couple import (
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


def test_rib_lim_floor_applies_when_deceased_claimed_early() -> None:
    # Single-earner dies right after claiming at 62 (70% of PIA); survivor at FRA gets 82.5% floor.
    result = optimize_couple_social_security(
        primary_pia_monthly=2000.0,
        spouse_pia_monthly=0.0,
        primary_life_expectancy=63,
        spouse_life_expectancy=85,
    )
    assert result["optimal"]["totalLifetimeBenefit"] > 0.0
    assert any("82.5%" in note for note in result["assumptions"])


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
