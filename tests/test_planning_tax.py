# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Tests for the tax-aware withdrawal engine."""

from __future__ import annotations

import pytest

from nexus_core.engine.planning import (
    InfeasiblePlanError,
    StateResidencyChange,
    tax_aware_withdrawal,
)
from nexus_core.engine.planning.income_model import stacked_ltcg_tax
from nexus_core.engine.planning.state_tax import reference_state_tax_rule
from nexus_core.engine.planning.tables import TableError, reference_bracket_table
from nexus_core.engine.planning.tax import ltcg_tax, ordinary_tax

_ACCOUNTS = [
    {"type": "taxable", "balance": 200000, "allocation": {"us_equity": 1.0}},
    {"type": "traditional", "balance": 800000, "allocation": {"us_equity": 0.6, "us_bonds": 0.4}},
    {"type": "roth", "balance": 300000, "allocation": {"us_equity": 1.0}},
]


def test_ordinary_tax_progressive_married_joint() -> None:
    # 2026: income 130,000 - 32,200 std ded = 97,800 taxable (below the 100,800 12% top):
    # 24,800*.10 + (97,800-24,800)*.12 = 2,480 + 8,760 = 11,240
    assert round(ordinary_tax(130_000, "married_joint")) == 11240


def test_ordering_taxable_first_when_young() -> None:
    r = tax_aware_withdrawal(
        year=2026,
        filing_status="married_joint",
        accounts=_ACCOUNTS,
        gross_need=120_000,
        age=65,
        other_taxable_income=0,
    )
    assert [w["type"] for w in r["withdrawals"]] == ["taxable"]  # age<73 ⇒ no RMD; taxable first
    assert r["withdrawals"][0]["gross"] == 120_000
    assert r["taxTableYear"] == 2026
    assert r["taxTableVersion"] == "federal-income-tax-reference-2026-v2"
    assert r["rmdSatisfied"] is True  # RMD = 0
    assert 0.0 <= r["effectiveRate"] <= 1.0


def test_roth_is_tax_free() -> None:
    r = tax_aware_withdrawal(
        year=2026,
        filing_status="single",
        accounts=[{"type": "roth", "balance": 300000, "allocation": {"x": 1.0}}],
        gross_need=50_000,
        age=70,
        other_taxable_income=0,
    )
    assert r["withdrawals"][0]["type"] == "roth"
    assert r["withdrawals"][0]["tax"] == 0.0
    assert r["totalTax"] == 0.0


def test_rmd_enforced_at_73_plus() -> None:
    r = tax_aware_withdrawal(
        year=2026,
        filing_status="single",
        accounts=[
            {"type": "traditional", "balance": 1_000_000, "allocation": {"x": 1.0}},
            {"type": "taxable", "balance": 500_000, "allocation": {"x": 1.0}},
        ],
        gross_need=10_000,
        age=80,
        other_taxable_income=0,
    )
    # RMD at 80 = 1,000,000 / 20.2 ≈ 49,505 — taken even though it exceeds the need.
    traditional = next(w for w in r["withdrawals"] if w["type"] == "traditional")
    assert traditional["gross"] > 49_000
    assert r["rmdSatisfied"] is True
    assert traditional["tax"] > 0  # ordinary income


def test_birth_year_policy_defers_rmd_for_1960_plus_cohort() -> None:
    r = tax_aware_withdrawal(
        year=2026,
        filing_status="single",
        accounts=[
            {"type": "traditional", "balance": 1_000_000, "allocation": {"x": 1.0}},
            {"type": "taxable", "balance": 500_000, "allocation": {"x": 1.0}},
        ],
        gross_need=10_000,
        age=73,
        other_taxable_income=0,
        birth_year=1960,
    )
    assert r["rmdStartAge"] == 75
    assert r["withdrawals"][0]["type"] == "taxable"
    assert r["withdrawals"][0]["gross"] == 10_000
    assert r["rmdSatisfied"] is True


def test_birth_year_policy_enforces_rmd_at_75_for_1960_plus_cohort() -> None:
    r = tax_aware_withdrawal(
        year=2026,
        filing_status="single",
        accounts=[
            {"type": "traditional", "balance": 1_000_000, "allocation": {"x": 1.0}},
            {"type": "taxable", "balance": 500_000, "allocation": {"x": 1.0}},
        ],
        gross_need=10_000,
        age=75,
        other_taxable_income=0,
        birth_year=1960,
    )
    traditional = next(w for w in r["withdrawals"] if w["type"] == "traditional")
    assert traditional["gross"] == round(1_000_000 / 24.6, 2)
    assert r["rmdStartAge"] == 75
    assert r["rmdSatisfied"] is True


def test_unregistered_tax_year_fails_closed() -> None:
    with pytest.raises(ValueError, match="no reference federal tax table registered"):
        tax_aware_withdrawal(
            year=2025,
            filing_status="single",
            accounts=[{"type": "taxable", "balance": 100_000, "allocation": {"x": 1.0}}],
            gross_need=10_000,
            age=65,
            other_taxable_income=0,
        )


def test_state_rules_for_a_later_year_use_the_newest_registered_year() -> None:
    # Federal 2027 tables are registered and state rules stop at 2026. A 2027
    # request with a state used to raise; it now runs and names both years.
    r = tax_aware_withdrawal(
        year=2027,
        filing_status="single",
        accounts=[{"type": "traditional", "balance": 100_000, "allocation": {"x": 1.0}}],
        gross_need=10_000,
        age=50,
        other_taxable_income=0,
        state="IL",
    )
    assert r["taxTableYear"] == 2027
    assert r["stateTaxTableYear"] == 2026
    assert r["stateTaxModeled"] is True

    with pytest.raises(TableError, match="no reference state tax rules registered"):
        reference_state_tax_rule("IL", 2025)


def test_traditional_taxed_as_ordinary_income() -> None:
    r = tax_aware_withdrawal(
        year=2026,
        filing_status="single",
        accounts=[{"type": "traditional", "balance": 500_000, "allocation": {"x": 1.0}}],
        gross_need=80_000,
        age=65,
        other_taxable_income=0,
    )
    trad = r["withdrawals"][0]
    assert trad["type"] == "traditional"
    assert trad["tax"] > 0
    assert r["totalTax"] == trad["tax"]


def test_state_tax_exposes_federal_and_state_split() -> None:
    r = tax_aware_withdrawal(
        year=2026,
        filing_status="single",
        accounts=[{"type": "traditional", "balance": 500_000, "allocation": {"x": 1.0}}],
        gross_need=80_000,
        age=50,
        other_taxable_income=0,
        state="PA",
    )
    trad = r["withdrawals"][0]

    assert r["stateCode"] == "PA"
    assert r["stateTaxModeled"] is True
    assert r["stateTax"] == pytest.approx(2_456.0)
    assert r["taxTableSource"].startswith("IRS Rev. Proc.")
    assert r["taxTableLastVerified"] == "2026-10-22"
    assert r["stateTaxTableSource"].startswith("Pennsylvania Department")
    assert r["stateTaxTableLastVerified"] == "2026-07-08"
    assert trad["stateTax"] == pytest.approx(2_456.0)
    assert trad["federalTax"] > 0.0
    assert trad["tax"] == pytest.approx(trad["federalTax"] + trad["stateTax"])
    assert r["totalTax"] == pytest.approx(r["federalTax"] + r["stateTax"])


def test_state_tax_pa_retirement_age_excludes_traditional_distribution() -> None:
    r = tax_aware_withdrawal(
        year=2026,
        filing_status="single",
        accounts=[{"type": "traditional", "balance": 500_000, "allocation": {"x": 1.0}}],
        gross_need=80_000,
        age=65,
        other_taxable_income=0,
        state="PA",
    )

    assert r["stateCode"] == "PA"
    assert r["stateTaxModeled"] is True
    assert r["stateTax"] == 0.0


def test_state_tax_residency_change_uses_projection_year() -> None:
    no_change = tax_aware_withdrawal(
        year=2026,
        filing_status="single",
        accounts=[{"type": "traditional", "balance": 500_000, "allocation": {"x": 1.0}}],
        gross_need=50_000,
        age=50,
        other_taxable_income=0,
        state="PA",
        projection_year=2026,
    )
    changed = tax_aware_withdrawal(
        year=2026,
        filing_status="single",
        accounts=[{"type": "traditional", "balance": 500_000, "allocation": {"x": 1.0}}],
        gross_need=50_000,
        age=50,
        other_taxable_income=0,
        state="PA",
        residency_change=StateResidencyChange(year=2027, from_state="PA", to_state="FL"),
        projection_year=2027,
    )

    assert no_change["stateCode"] == "PA"
    assert no_change["stateTax"] > 0.0
    assert changed["stateCode"] == "FL"
    assert changed["stateTax"] == 0.0


def test_bracketed_state_tax_stacks_on_other_income() -> None:
    r = tax_aware_withdrawal(
        year=2026,
        filing_status="single",
        accounts=[{"type": "traditional", "balance": 100_000, "allocation": {"x": 1.0}}],
        gross_need=10_000,
        age=50,
        other_taxable_income=10_000,
        state="MS",
    )

    assert r["stateCode"] == "MS"
    assert r["stateTax"] == pytest.approx(400.0)  # 10,000 above the 10,000 band at 4%
    assert r["withdrawals"][0]["stateTax"] == pytest.approx(400.0)


def test_state_tax_notes_include_rule_caveats() -> None:
    r = tax_aware_withdrawal(
        year=2026,
        filing_status="single",
        accounts=[{"type": "taxable", "balance": 100_000, "allocation": {"x": 1.0}}],
        gross_need=20_000,
        age=60,
        other_taxable_income=0,
        state="WA",
    )

    assert r["stateTax"] == 0.0
    assert any("capital-gains excise" in note for note in r["stateTaxNotes"])


def test_unregistered_state_marks_state_tax_unmodeled() -> None:
    r = tax_aware_withdrawal(
        year=2026,
        filing_status="single",
        accounts=[{"type": "traditional", "balance": 500_000, "allocation": {"x": 1.0}}],
        gross_need=50_000,
        age=50,
        other_taxable_income=0,
        state="CA",
    )

    assert r["stateCode"] == "CA"
    assert r["stateTaxModeled"] is False
    assert r["stateTax"] == 0.0
    assert "not modeled" in r["stateTaxNotes"][0]


def test_infeasible_when_need_exceeds_balances() -> None:
    with pytest.raises(InfeasiblePlanError):
        tax_aware_withdrawal(
            year=2026,
            filing_status="single",
            accounts=[{"type": "roth", "balance": 10_000, "allocation": {"x": 1.0}}],
            gross_need=50_000,
            age=65,
            other_taxable_income=0,
        )


def test_bad_filing_status_raises_value_error() -> None:
    with pytest.raises(ValueError, match="filingStatus"):
        tax_aware_withdrawal(
            year=2026,
            filing_status="nope",
            accounts=_ACCOUNTS,
            gross_need=1_000,
            age=65,
            other_taxable_income=0,
        )


def test_ltcg_tax_stacks_a_large_gain_on_zero_ordinary_income() -> None:
    # The rate used to come from ordinary income alone, so a gain with no other
    # income was taxed at 0%. The gain now fills the bands from the bottom, after
    # the unused standard deduction.
    table = reference_bracket_table(2026)
    taxable_gain = 1_000_000.0 - table.standard_deduction["single"]
    expected = stacked_ltcg_tax(0.0, taxable_gain, table.ltcg_breakpoints["single"])

    tax = ltcg_tax(1_000_000.0, 0.0, "single", year=2026)

    assert tax == pytest.approx(expected)
    assert tax == pytest.approx(162_087.5)  # 496,050 at 15% + 438,400 at 20%


def test_ltcg_tax_splits_a_gain_that_straddles_the_zero_rate_breakpoint() -> None:
    # 2026 single: 60,000 - 16,100 standard deduction = 43,900 of taxable ordinary
    # income. The 0% band ends at 49,450, so 5,550 of the gain is taxed at 0% and
    # the other 4,450 at 15%.
    assert ltcg_tax(10_000.0, 60_000.0, "single", year=2026) == pytest.approx(667.5)


def test_large_taxable_withdrawal_with_no_other_income_is_taxed() -> None:
    r = tax_aware_withdrawal(
        year=2026,
        filing_status="single",
        accounts=[{"type": "taxable", "balance": 2_000_000, "allocation": {"x": 1.0}}],
        gross_need=2_000_000,
        age=60,
        other_taxable_income=0,
    )
    # Half the draw is the assumed gain: 1,000,000, taxed as in the first test.
    assert r["totalTax"] == pytest.approx(162_087.5)
    assert r["effectiveRate"] == pytest.approx(0.081, abs=1e-4)
