# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Unit tests for the deterministic cash-flow + net-worth projection engine."""

from __future__ import annotations

from typing import Any

import pytest

from nexus_core.engine.planning import project_cash_flow
from nexus_core.engine.planning.tax import ordinary_tax


def _project(**overrides: Any) -> dict[str, Any]:
    """A flat-growth accumulation projection; override per test."""
    params: dict[str, Any] = {
        "current_age": 40,
        "retirement_age": 65,
        "terminal_age": 41,  # two rows (ages 40, 41)
        "current_income": 100_000.0,
        "current_expenses": 40_000.0,
        "current_portfolio": 0.0,
        "filing_status": "married_joint",
        "income_growth_rate": 0.0,
        "expense_inflation_rate": 0.0,
        "expected_return": 0.0,
        "retirement_income": 0.0,
        "current_liabilities": 0.0,
    }
    params.update(overrides)
    return project_cash_flow(**params)


def test_structure_and_keys() -> None:
    result = _project(terminal_age=70)
    assert set(result) == {"years", "aggregate", "lifetimeTax", "assumptions"}
    assert len(result["years"]) == 70 - 40 + 1
    row = result["years"][0]
    assert set(row) == {
        "age",
        "year",
        "phase",
        "earnedIncome",
        "retirementIncome",
        "income",
        "expenses",
        "taxes",
        "netCashFlow",
        "portfolioBalance",
        "liabilities",
        "netWorth",
    }
    assert row["age"] == 40
    assert row["phase"] == "accumulation"


def test_multi_account_reconciles_single_bucket_with_identical_returns_no_penalties() -> None:
    common = {
        "current_age": 70,
        "retirement_age": 65,
        "terminal_age": 73,
        "current_income": 0.0,
        "retirement_income": 20_000.0,
        "current_expenses": 55_000.0,
        "current_portfolio": 200_000.0,
        "filing_status": "single",
        "expected_return": 0.04,
        "expense_inflation_rate": 0.0,
    }
    single = _project(**common)
    multi = _project(
        **common,
        account_balances={"taxable": 0.0, "traditional": 200_000.0, "roth": 0.0},
        account_returns={"taxable": 0.04, "traditional": 0.04, "roth": 0.04},
    )

    assert len(single["years"]) == len(multi["years"])
    for single_row, multi_row in zip(single["years"], multi["years"], strict=True):
        assert multi_row["portfolioBalance"] == pytest.approx(single_row["portfolioBalance"])
        assert multi_row["netWorth"] == pytest.approx(single_row["netWorth"])
        assert multi_row["taxes"] == pytest.approx(single_row["taxes"])
        assert multi_row["accountBalances"]["taxable"] >= 0.0
        assert multi_row["accountBalances"]["traditional"] >= 0.0
        assert multi_row["accountBalances"]["roth"] >= 0.0

    assert multi["aggregate"]["endingPortfolio"] == pytest.approx(
        single["aggregate"]["endingPortfolio"]
    )
    assert multi["aggregate"]["lifetimeEarlyWithdrawalPenalties"] == 0.0
    assert multi["assumptions"]["withdrawalOrder"] == ["taxable", "traditional", "roth"]


def test_multi_account_deficit_draws_taxable_first_then_traditional() -> None:
    result = _project(
        current_age=70,
        retirement_age=65,
        terminal_age=71,
        current_income=0.0,
        retirement_income=0.0,
        current_expenses=75_000.0,
        current_portfolio=250_000.0,
        filing_status="single",
        account_balances={"taxable": 20_000.0, "traditional": 230_000.0, "roth": 0.0},
    )
    y0 = result["years"][0]

    assert y0["withdrawalsByAccount"]["taxable"] == pytest.approx(20_000.0)
    assert y0["withdrawalsByAccount"]["traditional"] > 0.0
    assert y0["withdrawalsByAccount"]["roth"] == 0.0
    assert y0["accountBalances"]["taxable"] == pytest.approx(0.0)
    assert y0["earlyWithdrawalPenalty"] == 0.0


def test_multi_account_penalty_applies_before_59_half() -> None:
    result = _project(
        current_age=50,
        retirement_age=45,
        terminal_age=51,
        current_income=0.0,
        retirement_income=0.0,
        current_expenses=40_000.0,
        current_portfolio=120_000.0,
        filing_status="single",
        account_balances={"taxable": 0.0, "traditional": 120_000.0, "roth": 0.0},
        early_withdrawal_penalty_rate=0.10,
    )
    y0 = result["years"][0]

    assert y0["withdrawalsByAccount"]["traditional"] > 0.0
    assert y0["ordinaryTaxes"] > 0.0
    assert y0["earlyWithdrawalPenalty"] == pytest.approx(
        round(y0["withdrawalsByAccount"]["traditional"] * 0.10, 2), abs=0.02
    )
    assert result["aggregate"]["lifetimeEarlyWithdrawalPenalties"] > 0.0


def test_multi_account_roth_draw_is_not_ordinary_taxable() -> None:
    result = _project(
        current_age=70,
        retirement_age=65,
        terminal_age=71,
        current_income=0.0,
        retirement_income=0.0,
        current_expenses=50_000.0,
        current_portfolio=100_000.0,
        filing_status="single",
        account_balances={"taxable": 0.0, "traditional": 0.0, "roth": 100_000.0},
    )
    y0 = result["years"][0]

    assert y0["withdrawalsByAccount"]["roth"] == pytest.approx(50_000.0)
    assert y0["ordinaryTaxes"] == 0.0
    assert y0["taxes"] == 0.0
    assert result["assumptions"]["ordinaryTaxWithdrawalAccounts"] == ["traditional"]


def test_accumulation_exact_arithmetic() -> None:
    # No growth/inflation/return: each working year nets income - tax - expenses,
    # saved into a non-growing portfolio, so it stacks linearly.
    result = _project()
    expected_tax = ordinary_tax(100_000.0, "married_joint")
    # 2026 MFJ: taxable 67,800 = 100,000 - 32,200 standard deduction;
    # tax = 10%*24,800 + 12%*(67,800-24,800) = 2,480 + 5,160 = 7,640
    assert expected_tax == pytest.approx(7_640.0)
    expected_savings = 100_000.0 - expected_tax - 40_000.0  # 52_360
    y0, y1 = result["years"]
    assert y0["taxes"] == pytest.approx(7_640.0)
    assert y0["netCashFlow"] == pytest.approx(expected_savings)
    assert y0["portfolioBalance"] == pytest.approx(expected_savings)
    # Year 1: prior balance (no growth) + another year's savings.
    assert y1["portfolioBalance"] == pytest.approx(2 * expected_savings)
    assert y1["netWorth"] == pytest.approx(2 * expected_savings)


def test_accumulation_with_return_compounds() -> None:
    # With a positive return the prior balance grows before the new savings land.
    result = _project(expected_return=0.05)
    savings = 100_000.0 - ordinary_tax(100_000.0, "married_joint") - 40_000.0
    y0, y1 = result["years"]
    assert y0["portfolioBalance"] == pytest.approx(savings)  # 0 * 1.05 + savings
    assert y1["portfolioBalance"] == pytest.approx(savings * 1.05 + savings)


def test_liabilities_offset_net_worth() -> None:
    result = _project(current_portfolio=500_000.0, current_liabilities=200_000.0)
    assert result["aggregate"]["startingPortfolio"] == pytest.approx(500_000.0)
    assert result["aggregate"]["startingNetWorth"] == pytest.approx(300_000.0)
    for row in result["years"]:
        assert row["liabilities"] == pytest.approx(200_000.0)
        assert row["netWorth"] == pytest.approx(row["portfolioBalance"] - 200_000.0)


def test_lifetime_tax_rollup() -> None:
    result = _project()
    tax = result["lifetimeTax"]
    assert tax["totalIncome"] == pytest.approx(200_000.0)  # 100k x 2 years
    # 2026 MFJ year tax 7,640 (see test_accumulation_exact_arithmetic) x 2 = 15,280;
    # effective rate 15,280 / 200,000 = 0.0764
    assert tax["totalTaxesPaid"] == pytest.approx(2 * 7_640.0)
    assert tax["effectiveRate"] == pytest.approx(round((2 * 7_640.0) / 200_000.0, 4))
    # Lifetime taxes equal the sum of the per-year taxes.
    assert tax["totalTaxesPaid"] == pytest.approx(sum(r["taxes"] for r in result["years"]))


def test_already_retired_has_no_earned_income() -> None:
    # retirement_age below current_age => every projected year is retirement.
    result = _project(
        current_age=70,
        retirement_age=65,
        terminal_age=73,
        current_income=0.0,
        retirement_income=20_000.0,
        current_expenses=60_000.0,
        current_portfolio=500_000.0,
    )
    for row in result["years"]:
        assert row["phase"] == "retirement"
        assert row["earnedIncome"] == 0.0
        assert row["retirementIncome"] > 0.0
        # Guaranteed income < expenses => a funded deficit each year.
        assert row["netCashFlow"] < 0.0
    # The portfolio is drawn down year over year.
    balances = [r["portfolioBalance"] for r in result["years"]]
    assert balances == sorted(balances, reverse=True)


def test_retirement_income_cola_grows() -> None:
    result = _project(
        current_age=66,
        retirement_age=65,
        terminal_age=68,
        current_income=0.0,
        retirement_income=30_000.0,
        current_expenses=20_000.0,
        current_portfolio=1_000_000.0,
        expense_inflation_rate=0.02,
    )
    incomes = [r["retirementIncome"] for r in result["years"]]
    assert incomes[0] == pytest.approx(30_000.0)
    assert incomes[1] == pytest.approx(30_000.0 * 1.02)
    assert incomes[2] == pytest.approx(30_000.0 * 1.02**2)


def test_deficit_withdrawal_is_grossed_up_for_tax() -> None:
    # A retired year where guaranteed income cannot cover spending: the withdrawal
    # must cover expenses AND the tax on the withdrawal itself.
    result = _project(
        current_age=70,
        retirement_age=65,
        terminal_age=71,
        current_income=0.0,
        retirement_income=20_000.0,
        current_expenses=60_000.0,
        current_portfolio=2_000_000.0,
        filing_status="single",
    )
    y0 = result["years"][0]
    # netCashFlow = income - tax - expenses is the (negative) deficit, and the
    # portfolio withdrawal that funds it is exactly its magnitude; so the
    # grossed-up identity income + withdrawal - tax == expenses must hold.
    withdrawal = -y0["netCashFlow"]
    assert y0["income"] + withdrawal - y0["taxes"] == pytest.approx(60_000.0, abs=0.05)
    assert y0["taxes"] == pytest.approx(ordinary_tax(y0["income"] + withdrawal, "single"), abs=0.05)


def test_depletion_marks_age_and_floors_at_zero() -> None:
    result = _project(
        current_age=80,
        retirement_age=65,
        terminal_age=85,
        current_income=0.0,
        retirement_income=10_000.0,
        current_expenses=80_000.0,
        current_portfolio=30_000.0,
        filing_status="single",
    )
    agg = result["aggregate"]
    assert agg["depletionAge"] == 80  # first year's deficit exceeds the portfolio
    assert agg["fundedThroughTerminal"] is False
    assert result["years"][0]["portfolioBalance"] == 0.0
    assert all(r["portfolioBalance"] >= 0.0 for r in result["years"])


def test_post_depletion_tax_is_on_base_income_only() -> None:
    # Once the portfolio is exhausted the desired (grossed-up) withdrawal cannot
    # be taken, so the year's tax must be computed on the ACTUAL withdrawal — NOT
    # on money that was never withdrawn (the regression: taxing the desired draw
    # post-depletion massively overstated lifetime tax + the effective rate).
    result = _project(
        current_age=80,
        retirement_age=65,
        terminal_age=83,
        current_income=0.0,
        retirement_income=40_000.0,
        current_expenses=100_000.0,
        current_portfolio=50_000.0,
        filing_status="single",
    )
    y0, y1, y2, y3 = result["years"]
    assert result["aggregate"]["depletionAge"] == 80
    # Depletion year: the $50k that was actually there is withdrawn, so tax is on
    # base income ($40k) + the actual $50k draw, not the (larger) desired draw.
    assert y0["taxes"] == pytest.approx(ordinary_tax(90_000.0, "single"))
    # After full depletion: nothing left to draw, so tax is on base income alone.
    base_only_tax = ordinary_tax(40_000.0, "single")
    for row in (y1, y2, y3):
        assert row["portfolioBalance"] == 0.0
        assert row["netCashFlow"] == 0.0
        assert row["taxes"] == pytest.approx(base_only_tax)
    # The lifetime effective rate stays sane (would have ballooned under the bug).
    assert result["lifetimeTax"]["effectiveRate"] < 0.25


def test_rejects_non_finite_inputs() -> None:
    # NaN / Inf must be rejected at validation (else they propagate to the output
    # and crash JSON serialization with a 500 instead of a clean 400).
    with pytest.raises(ValueError, match="finite"):
        _project(current_income=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        _project(current_portfolio=float("inf"))
    with pytest.raises(ValueError, match="finite"):
        _project(expected_return=float("nan"))


def test_funded_through_terminal_true_when_no_depletion() -> None:
    result = _project(current_portfolio=100_000.0, terminal_age=60)
    assert result["aggregate"]["depletionAge"] is None
    assert result["aggregate"]["fundedThroughTerminal"] is True


def test_peak_net_worth_tracked() -> None:
    result = _project(terminal_age=64)  # all accumulation, monotonically rising
    agg = result["aggregate"]
    peak = max(r["netWorth"] for r in result["years"])
    assert agg["peakNetWorth"] == pytest.approx(peak)
    assert agg["peakNetWorthAge"] == result["years"][-1]["age"]


def test_base_year_maps_to_calendar_years() -> None:
    result = _project(terminal_age=43, base_year=2026)
    years = [r["year"] for r in result["years"]]
    assert years == [2026, 2027, 2028, 2029]
    # Without base_year the year is the 0-based index.
    idx = [r["year"] for r in _project(terminal_age=43)["years"]]
    assert idx == [0, 1, 2, 3]


def test_assumptions_echoed() -> None:
    result = _project(income_growth_rate=0.04, expected_return=0.06)
    a = result["assumptions"]
    assert a["filingStatus"] == "married_joint"
    assert a["taxTableYear"] == 2026
    assert a["taxTableVersion"] == "federal-income-tax-reference-2026-v2"
    assert a["taxTableSource"].startswith("IRS Rev. Proc.")
    assert a["taxTableLastVerified"] == "2026-10-22"
    assert a["incomeGrowthRate"] == pytest.approx(0.04)
    assert a["expectedReturn"] == pytest.approx(0.06)
    assert a["retirementIncomeGrowthRate"] == pytest.approx(a["expenseInflationRate"])


def test_determinism() -> None:
    assert _project(terminal_age=60) == _project(terminal_age=60)


@pytest.mark.parametrize(
    "overrides, fragment",
    [
        ({"terminal_age": 40}, "terminal_age must be greater"),
        ({"terminal_age": 39}, "terminal_age must be greater"),
        ({"current_age": -1}, "current_age must be in"),
        ({"current_age": 10, "terminal_age": 200}, "at most"),
        ({"current_income": -5.0}, "current_income must be a finite non-negative"),
        ({"current_portfolio": -1.0}, "current_portfolio must be a finite non-negative"),
        ({"expected_return": -1.5}, "expected_return must be a finite number > -1"),
        ({"filing_status": "joint"}, "filing_status must be one of"),
        ({"tax_year": 2025}, "no reference federal tax table registered"),
    ],
)
def test_validation_errors(overrides: dict[str, Any], fragment: str) -> None:
    with pytest.raises(ValueError, match=fragment):
        _project(**overrides)


# ── Forced required minimum distributions (opt-in via birth_year) ───────────
# Uniform Lifetime Table (26 CFR 1.401(a)(9)-9(c)): age 74 → 25.5, 75 → 24.6,
# 76 → 23.7. SECURE 2.0 applicable age: 73 for 1951–1959, 75 for 1960+.


def _retiree(**overrides: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "current_age": 75,
        "retirement_age": 65,
        "terminal_age": 76,
        "current_income": 0.0,
        "current_expenses": 60_000.0,
        "current_portfolio": 1_500_000.0,
        "account_balances": {"taxable": 500_000.0, "traditional": 1_000_000.0, "roth": 0.0},
        "retirement_income": 80_000.0,  # covers spending before tax: no draw is needed
        "expected_return": 0.0,
        "expense_inflation_rate": 0.0,
        "birth_year": 1951,
        "base_year": 2026,  # born 1951, age 75 in 2026
    }
    params.update(overrides)
    return _project(**params)


def test_rmd_is_forced_when_spending_needs_no_withdrawal() -> None:
    row = _retiree()["years"][0]
    rmd = round(1_000_000.0 / 24.6, 2)  # 40,650.41 at age 75
    assert row["requiredMinimumDistribution"] == rmd
    assert row["withdrawalsByAccount"]["traditional"] == rmd
    assert row["accountBalances"]["traditional"] == round(1_000_000.0 - 1_000_000.0 / 24.6, 2)


def test_rmd_is_ordinary_income_and_the_after_tax_excess_is_reinvested() -> None:
    row = _retiree()["years"][0]
    rmd = 1_000_000.0 / 24.6
    tax = ordinary_tax(80_000.0 + rmd, "married_joint", year=2026)
    assert row["taxes"] == round(tax, 2)
    excess = 80_000.0 + rmd - tax - 60_000.0
    assert row["accountBalances"]["taxable"] == round(500_000.0 + excess, 2)
    assert row["netCashFlow"] == round(excess - rmd, 2)


def test_next_year_rmd_uses_the_prior_year_end_traditional_balance() -> None:
    years = _retiree(expected_return=0.05, account_returns=None)["years"]
    end_75 = (1_000_000.0 - 1_000_000.0 / 24.6) * 1.05
    assert years[1]["requiredMinimumDistribution"] == round(end_75 / 23.7, 2)


def test_rmd_start_age_follows_birth_year() -> None:
    # Age 74: a 1960 birth year starts at 75 (no RMD); 1955 starts at 73.
    young = _retiree(current_age=74, terminal_age=75, birth_year=1960, base_year=2034)["years"]
    assert young[0]["requiredMinimumDistribution"] == 0.0
    assert young[1]["requiredMinimumDistribution"] == round(1_000_000.0 / 24.6, 2)
    older = _retiree(current_age=74, terminal_age=75, birth_year=1955, base_year=2029)["years"]
    assert older[0]["requiredMinimumDistribution"] == round(1_000_000.0 / 25.5, 2)


def test_rmd_counts_toward_spending_before_the_waterfall() -> None:
    # A $350k spend with no other income: the RMD funds part of it and the
    # rest is drawn taxable-first; traditional is drawn by exactly the RMD.
    row = _retiree(retirement_income=0.0, current_expenses=350_000.0)["years"][0]
    rmd = round(1_000_000.0 / 24.6, 2)
    assert row["withdrawalsByAccount"]["traditional"] == rmd
    assert row["withdrawalsByAccount"]["taxable"] > 0.0
    assert row["withdrawalsByAccount"]["roth"] == 0.0


def test_lifetime_rmds_and_assumptions_are_reported() -> None:
    out = _retiree()
    total = sum(r["requiredMinimumDistribution"] for r in out["years"])
    assert out["aggregate"]["lifetimeRequiredMinimumDistributions"] == pytest.approx(
        total, abs=0.02
    )
    assert out["assumptions"]["rmdStartAge"] == 73
    assert out["assumptions"]["rmdTable"] == "IRS Uniform Lifetime Table"


def test_no_birth_year_leaves_the_projection_unchanged() -> None:
    with_none = _retiree(birth_year=None)
    assert "requiredMinimumDistribution" not in with_none["years"][0]
    assert with_none["years"][0]["withdrawalsByAccount"]["traditional"] == 0.0
    assert "rmdStartAge" not in with_none["assumptions"]


def test_birth_year_requires_account_balances() -> None:
    with pytest.raises(ValueError, match="requires account_balances"):
        _project(birth_year=1951)


def test_rmd_counts_in_income_so_the_effective_rate_stays_below_one() -> None:
    # Review finding 1 (a513f9e): age 80, born 1951, MFJ, $15k other income,
    # $3M traditional. The RMD (3,000,000 / 20.2 at age 80) is taxed, so it
    # must also be in the income the effective rate divides by.
    out = _retiree(
        current_age=80,
        terminal_age=81,
        base_year=2031,
        retirement_income=15_000.0,
        current_expenses=10_000.0,
        account_balances={"taxable": 0.0, "traditional": 3_000_000.0, "roth": 0.0},
        current_portfolio=3_000_000.0,
    )
    row = out["years"][0]
    rmd = round(3_000_000.0 / 20.2, 2)
    assert row["requiredMinimumDistribution"] == rmd
    assert row["income"] == round(15_000.0 + 3_000_000.0 / 20.2, 2)
    assert 0.0 < out["lifetimeTax"]["effectiveRate"] < 1.0
    assert out["lifetimeTax"]["totalIncome"] == pytest.approx(
        sum(r["income"] for r in out["years"]), abs=0.02
    )


def test_birth_year_must_agree_with_current_age() -> None:
    # Review finding 2: born 1951 is 75 in 2026, not 70.
    with pytest.raises(ValueError, match="does not agree with current_age"):
        _retiree(current_age=70, terminal_age=71, base_year=2026)
    assert _retiree(current_age=75, terminal_age=76, base_year=2026)["years"]


def test_deficit_year_with_an_rmd_moves_cash_flow_and_balances_by_both() -> None:
    # Review finding 5: a deficit year where the RMD funds part of the spend.
    out = _retiree(retirement_income=0.0, current_expenses=350_000.0)
    row = out["years"][0]
    rmd = row["requiredMinimumDistribution"]
    drawn = row["withdrawalsByAccount"]  # traditional already includes the RMD
    total = drawn["taxable"] + drawn["traditional"] + drawn["roth"]
    assert rmd > 0.0 and total > rmd
    assert row["netCashFlow"] == pytest.approx(-total, abs=0.02)
    assert row["portfolioBalance"] == pytest.approx(1_500_000.0 - total, abs=0.02)
    assert out["aggregate"]["lifetimeWithdrawals"] == pytest.approx(
        sum(sum(r["withdrawalsByAccount"].values()) for r in out["years"]), abs=0.05
    )


def test_scheduled_income_is_counted_only_during_its_inclusive_ages() -> None:
    from nexus_core.engine.planning.income_layering import IncomeStream

    result = project_cash_flow(
        current_age=60,
        retirement_age=63,
        terminal_age=64,
        current_income=0,
        current_expenses=0,
        current_portfolio=0,
        income_streams=(IncomeStream("annuity", 2000.0, 61, 62),),
    )
    assert [(r["age"], r["scheduledIncome"]) for r in result["years"]] == [
        (60, 0),
        (61, 2000),
        (62, 2000),
        (63, 0),
        (64, 0),
    ]


def test_partially_taxable_scheduled_income_preserves_full_cash_receipt() -> None:
    from nexus_core.engine.planning.income_layering import IncomeStream

    def year(portion: float) -> dict:
        return project_cash_flow(
            current_age=60,
            retirement_age=60,
            terminal_age=61,
            current_income=0,
            current_expenses=0,
            current_portfolio=0,
            income_streams=(IncomeStream("annuity", 90000, 60, taxable_portion_pct=portion),),
        )["years"][0]

    exempt, partial, ordinary = (year(p) for p in (0, 50, 100))
    assert exempt["income"] == partial["income"] == ordinary["income"] == 90000
    assert exempt["taxes"] == 0 < partial["taxes"] < ordinary["taxes"]
    for row in (exempt, partial, ordinary):
        assert row["portfolioBalance"] == pytest.approx(row["income"] - row["taxes"], abs=0.01)


@pytest.mark.parametrize("portion", [0, 50, 100])
@pytest.mark.parametrize("multi_account", [False, True])
def test_scheduled_cash_funds_deficit_spending(portion: int, multi_account: bool) -> None:
    from nexus_core.engine.planning.income_layering import IncomeStream

    start = 200_000
    balances = {"traditional": start, "taxable": 0, "roth": 0} if multi_account else None
    row = project_cash_flow(
        current_age=65,
        retirement_age=65,
        terminal_age=66,
        current_income=0,
        current_expenses=120_000,
        current_portfolio=start,
        expected_return=0,
        account_balances=balances,
        account_returns={key: 0 for key in balances} if balances else None,
        income_streams=(IncomeStream("annuity", 60_000, 65, taxable_portion_pct=portion),),
    )["years"][0]
    assert row["portfolioBalance"] == pytest.approx(
        start + row["income"] - row["taxes"] - row["expenses"], abs=0.02
    )
