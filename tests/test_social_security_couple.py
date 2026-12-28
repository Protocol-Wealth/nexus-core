# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Unit tests for the couple Social Security claiming-age optimizer."""

from __future__ import annotations

import pytest

from nexus_core.disclaimers import MC_DISCLAIMER
from nexus_core.engine.planning import (
    SocialSecurityIncome,
    household_social_security_benefits,
    income_layering,
)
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


@pytest.mark.parametrize("lower_pia", [1100, 0])
def test_swap_symmetry_for_optimal_total(lower_pia: int) -> None:
    a = optimize_couple_social_security(
        primary_pia_monthly=2800.0,
        spouse_pia_monthly=lower_pia,
        top_n=81,
        primary_life_expectancy=84,
        spouse_life_expectancy=90,
    )
    b = optimize_couple_social_security(
        primary_pia_monthly=lower_pia,
        top_n=81,
        spouse_pia_monthly=2800.0,
        primary_life_expectancy=90,
        spouse_life_expectancy=84,
    )
    assert a["optimal"]["totalLifetimeBenefit"] == pytest.approx(
        b["optimal"]["totalLifetimeBenefit"], abs=0.01
    )
    for left, right in zip(a["topPairs"], b["topPairs"], strict=True):
        assert left["primaryClaimAge"] == right["spouseClaimAge"]
        assert left["spouseClaimAge"] == right["primaryClaimAge"]
        assert left["totalLifetimeBenefit"] == right["totalLifetimeBenefit"]
    assert a["optimal"]["primaryClaimAge"] == b["optimal"]["spouseClaimAge"]
    assert a["optimal"]["spouseClaimAge"] == b["optimal"]["primaryClaimAge"]


@pytest.mark.parametrize(
    ("claim", "death", "last_age", "expected"),
    [
        # At 63, min(2000 * (1 - .285 * 4/7), max(1400, .825 * 2000)) = 1650.
        (62, 62, 63, 12 * 1650),
        # At 64, 1 - .285 * 3/7 rounds to .877857. Keep it through 85 (22 years).
        (67, 63, 85, 22 * 12 * 2000 * 0.877857),
        # Paid through 68, so two years of credits accrue before death: 2000 * 1.16 = 2320.
        (70, 68, 69, 12 * 2320),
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


@pytest.mark.parametrize("low", [0, 1000, 1499, 1500, 1501, 3000])
@pytest.mark.parametrize("reverse", [False, True])
def test_all_claim_pairs_agree_at_70_in_either_order(low: int, reverse: bool) -> None:
    # FRA 67. Annual steps from 62 through 70, derived from monthly reductions.
    own = (0.70, 0.75, 0.80, 13 / 15, 14 / 15, 1, 1.08, 1.16, 1.24)
    spouse = (0.65, 0.70, 0.75, 5 / 6, 11 / 12, 1, 1, 1, 1)
    a, b = (low, 3000) if reverse else (3000, low)

    def totals(end: int) -> dict[tuple[int, int], float]:
        rows = optimize_couple_social_security(
            primary_pia_monthly=a,
            spouse_pia_monthly=b,
            primary_life_expectancy=end,
            spouse_life_expectancy=end,
            top_n=81,
        )["topPairs"]
        return {
            (r["primaryClaimAge"], r["spouseClaimAge"]): r["totalLifetimeBenefit"] for r in rows
        }

    # Subtract two public lifetime projections to isolate the year at age 70.
    before, after = totals(69), totals(70)
    for i, high_factor in enumerate(own):
        for j, low_factor in enumerate(own):
            excess = max(0, 1500 - low * max(1, low_factor)) * spouse[max(i, j)]
            monthly = 3000 * high_factor + low * low_factor + excess
            x, y = (62 + j, 62 + i) if reverse else (62 + i, 62 + j)
            snapshot = household_social_security_benefits(
                primary_pia_monthly=a,
                spouse_pia_monthly=b,
                primary_claim_age=x,
                spouse_claim_age=y,
            )
            recipient = snapshot["primary" if reverse else "spouse"]
            assert recipient["spousalMonthlyBenefit"] == pytest.approx(excess, abs=0.0051)
            assert snapshot["householdMonthlyBenefit"] == pytest.approx(monthly, abs=0.011)
            timeline = income_layering(
                current_age=69,
                terminal_age=70,
                spending_target=0,
                filing_status="married_joint",
                social_security=SocialSecurityIncome(a, x),
                spouse_social_security=SocialSecurityIncome(b, y),
            )
            layers = timeline["years"][-1]["layers"]
            gross = next(r["gross"] for r in layers if r["source"] == "social_security")
            assert gross == pytest.approx(12 * monthly, abs=0.01)
            assert after[x, y] - before[x, y] == pytest.approx(12 * monthly, abs=0.011)


def test_two_zero_pias_have_nothing_to_compare() -> None:
    with pytest.raises(ValueError, match="positive PIA"):
        household_social_security_benefits(
            primary_pia_monthly=0, spouse_pia_monthly=0, primary_claim_age=62, spouse_claim_age=67
        )
    with pytest.raises(ValueError, match="positive PIA"):
        optimize_couple_social_security(
            primary_pia_monthly=0,
            spouse_pia_monthly=0,
            primary_life_expectancy=85,
            spouse_life_expectancy=85,
        )


@pytest.mark.parametrize("spouse", [None, SocialSecurityIncome(0, 67)])
def test_timeline_runs_with_confirmed_zero_benefits(spouse: SocialSecurityIncome | None) -> None:
    def run(
        own: SocialSecurityIncome | None, other: SocialSecurityIncome | None
    ) -> dict[str, object]:
        return income_layering(
            current_age=66,
            terminal_age=71,
            spending_target=50_000,
            filing_status="married_joint" if spouse else "single",
            social_security=own,
            spouse_social_security=other,
            account_balances={"taxable": 500_000},
        )

    zero, none = run(SocialSecurityIncome(0, 67), spouse), run(None, None)
    assert (zero["years"], zero["rollups"]) == (none["years"], none["rollups"])
    assumptions = zero["assumptions"]
    assert isinstance(assumptions, dict)
    assert "socialSecurityNotes" not in assumptions
    with pytest.raises(ValueError, match="claim_age"):
        run(SocialSecurityIncome(0, 61), spouse)


@pytest.mark.parametrize("reverse", [False, True])
def test_first_joint_payment_at_67(reverse: bool) -> None:
    high, low = SocialSecurityIncome(3000, 67), SocialSecurityIncome(1000, 62)
    a, b = (low, high) if reverse else (high, low)
    pias = {"primary_pia_monthly": a.pia_monthly, "spouse_pia_monthly": b.pia_monthly}
    snapshot = household_social_security_benefits(
        **pias, primary_claim_age=a.claim_age, spouse_claim_age=b.claim_age
    )
    worker = snapshot["primary" if reverse else "spouse"]
    assert worker["ownMonthlyBenefit"] == 700
    assert worker["spousalMonthlyBenefit"] == 500
    assert worker["payableMonthlyBenefit"] == 1200
    assert snapshot["householdMonthlyBenefit"] == 4200
    years = income_layering(
        current_age=66,
        terminal_age=67,
        spending_target=0,
        filing_status="married_joint",
        social_security=a,
        spouse_social_security=b,
    )["years"]
    assert [
        layer["gross"]
        for year in years
        for layer in year["layers"]
        if layer["source"] == "social_security"
    ] == [700 * 12, 4200 * 12]
    rows = optimize_couple_social_security(
        **pias, primary_life_expectancy=67, spouse_life_expectancy=67, top_n=81
    )["topPairs"]
    pair = next(
        row
        for row in rows
        if (row["primaryClaimAge"], row["spouseClaimAge"]) == (a.claim_age, b.claim_age)
    )
    assert pair["totalLifetimeBenefit"] == (5 * 700 + 4200) * 12
