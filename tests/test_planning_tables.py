# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Tests for the injected tax/IRMAA tables + their wire-form parsers.

The ``from_dict`` parsers are the path a caller (pw-api) uses to inject a
snapshotted table over the wire, so they are part of the ABI.
"""

from __future__ import annotations

import math
from dataclasses import asdict
from typing import Any

import pytest

from nexus_core.engine.planning.tables import (
    _REFERENCE_IRMAA_TIERS_BY_YEAR,
    _REFERENCE_TAX_TABLE_VERSION_BY_YEAR,
    BracketTable,
    FilingStatus,
    IrmaaTable,
    StateConversionRule,
    TableError,
    reference_bracket_table,
    reference_irmaa_table,
    reference_state_rule,
)
from nexus_core.engine.planning.tax import ordinary_tax


def _bracket_table_to_wire(bt: BracketTable) -> dict[str, Any]:
    """Serialize a BracketTable to JSON-safe wire form (inf upper bound -> null)."""
    d = asdict(bt)
    d["ordinary_brackets"] = {
        fs: [[None if math.isinf(u) else u, r] for (u, r) in rows]
        for fs, rows in bt.ordinary_brackets.items()
    }
    return d


def test_bracket_table_round_trips_through_wire_form() -> None:
    bt = reference_bracket_table(2026)
    parsed = BracketTable.from_dict(_bracket_table_to_wire(bt))
    assert parsed.year == bt.year
    assert parsed.brackets_for("single") == bt.brackets_for("single")
    assert math.isinf(parsed.brackets_for("single")[-1][0])  # top bracket preserved as inf
    assert parsed.standard_deduction == bt.standard_deduction
    assert parsed.table_version == bt.table_version
    assert parsed.source == bt.source
    assert parsed.last_verified == bt.last_verified
    assert parsed.niit_threshold == bt.niit_threshold
    assert parsed.ss_provisional_thresholds == bt.ss_provisional_thresholds


def test_irmaa_table_round_trips_through_wire_form() -> None:
    it = reference_irmaa_table("married_joint", 2025)
    parsed = IrmaaTable.from_dict(asdict(it))
    assert parsed.source_year == 2025
    assert parsed.filing_status == "married_joint"
    assert parsed.table_version == it.table_version
    assert parsed.source == it.source
    assert parsed.last_verified == it.last_verified
    assert [t.magi_floor for t in parsed.tiers] == [t.magi_floor for t in it.tiers]


def test_reference_bracket_table_rejects_year_before_oldest_table() -> None:
    with pytest.raises(TableError, match="no reference federal tax table registered"):
        reference_bracket_table(min(_REFERENCE_TAX_TABLE_VERSION_BY_YEAR) - 1)


def test_reference_irmaa_table_rejects_source_year_before_oldest_table() -> None:
    with pytest.raises(TableError, match="no reference IRMAA table registered"):
        reference_irmaa_table("single", min(_REFERENCE_IRMAA_TIERS_BY_YEAR) - 1)


def test_year_after_newest_table_uses_newest_table_and_says_so() -> None:
    newest = max(_REFERENCE_TAX_TABLE_VERSION_BY_YEAR)
    later = reference_bracket_table(newest + 1)
    assert later.year == newest
    assert later == reference_bracket_table(newest)

    newest_irmaa = max(_REFERENCE_IRMAA_TIERS_BY_YEAR)
    later_irmaa = reference_irmaa_table("single", newest_irmaa + 1)
    assert later_irmaa.source_year == newest_irmaa
    assert later_irmaa == reference_irmaa_table("single", newest_irmaa)


# Rev. Proc. 2026-35 (https://www.irs.gov/pub/irs-drop/rp-26-35.pdf; also IRB
# 2026-48, https://www.irs.gov/irb/2026-48_irb; fetched 2026-11-30). Section 3.01
# Tables 1-4: each "Over $X" bound with the "The Tax Is" base amount at that bound.
_REV_PROC_2026_35_TAX_AT_BOUND: dict[str, list[tuple[float, float]]] = {
    "single": [
        (12_800, 1_280.00),
        (52_025, 5_987.00),
        (109_125, 18_549.00),
        (208_325, 42_357.00),
        (264_550, 60_349.00),
        (661_375, 199_237.75),
    ],
    "married_joint": [
        (25_600, 2_560.00),
        (104_050, 11_974.00),
        (218_250, 37_098.00),
        (416_650, 84_714.00),
        (529_100, 120_698.00),
        (793_650, 213_290.50),
    ],
    "married_separate": [
        (12_800, 1_280.00),
        (52_025, 5_987.00),
        (109_125, 18_549.00),
        (208_325, 42_357.00),
        (264_550, 60_349.00),
        (396_825, 106_645.25),
    ],
    "head_of_household": [
        (18_250, 1_825.00),
        (69_650, 7_993.00),
        (109_100, 16_672.00),
        (208_300, 40_480.00),
        (264_550, 58_480.00),
        (661_350, 197_360.00),
    ],
}


@pytest.mark.parametrize("filing_status", list(_REV_PROC_2026_35_TAX_AT_BOUND))
def test_2027_brackets_match_rev_proc_2026_35(filing_status: FilingStatus) -> None:
    table = reference_bracket_table(2027)
    assert table.year == 2027
    bounds = _REV_PROC_2026_35_TAX_AT_BOUND[filing_status]
    assert [upper for upper, _ in table.brackets_for(filing_status)[:-1]] == [
        bound for bound, _ in bounds
    ]
    for bound, tax in bounds:
        assert ordinary_tax(bound, filing_status, std_deduction=0.0, year=2027) == (
            pytest.approx(tax, abs=0.005)
        )


def test_2027_deductions_and_capital_gains_match_rev_proc_2026_35() -> None:
    table = reference_bracket_table(2027)
    # Section 3.15(1) standard deduction.
    assert table.standard_deduction == {
        "single": 16_600.0,
        "married_joint": 33_200.0,
        "married_separate": 16_600.0,
        "head_of_household": 24_925.0,
    }
    # Section 3.15(3): $1,700, or $2,100 if unmarried and not a surviving spouse.
    assert table.additional_std_deduction_per_senior == {
        "single": 2_100.0,
        "married_joint": 1_700.0,
        "married_separate": 1_700.0,
        "head_of_household": 2_100.0,
    }
    # Section 3.03 maximum zero-rate and 15-percent-rate amounts.
    assert table.ltcg_breakpoints == {
        "single": (51_050.0, 563_200.0),
        "married_joint": (102_100.0, 633_600.0),
        "married_separate": (51_050.0, 316_800.0),
        "head_of_household": (68_350.0, 598_400.0),
    }


def test_state_rule_from_dict() -> None:
    rule = StateConversionRule.from_dict(
        {
            "state_code": "pa",
            "treatment": "exempt_retirement",
            "rate": 0.0307,
            "retirement_exempt_age": 59,
        }
    )
    assert rule.state_code == "PA"
    assert rule.treatment == "exempt_retirement"


def test_reference_state_rule_covers_s7_retirement_exclusion_states() -> None:
    pa = reference_state_rule("PA")
    il = reference_state_rule("IL")
    ia = reference_state_rule("IA")
    assert pa is not None and pa.treatment == "exempt_retirement"
    assert pa.source != "caller_provided"
    assert pa.last_verified == "2026-07-08"
    assert il is not None and il.treatment == "exempt_retirement"
    assert ia is not None and ia.treatment == "exempt_retirement"
    assert ia.retirement_exempt_age == 55


def test_reference_state_rates_rechecked_against_state_revenue_pages() -> None:
    # The page and sentence relied on sit beside each rate in tables.py.
    nc = reference_state_rule("NC")
    ms = reference_state_rule("MS")
    oh = reference_state_rule("OH")
    assert nc is not None and nc.rate == 0.0399
    assert ms is not None and ms.rate == 0.04
    assert oh is not None and oh.rate == 0.0275
    for rule in (nc, ms, oh):
        assert rule.last_verified == "2026-12-24"
        assert rule.table_version.endswith("-v2")

    # A row that was not re-checked keeps its earlier date and version.
    az = reference_state_rule("AZ")
    assert az is not None
    assert az.last_verified == "2026-07-08"
    assert az.table_version.endswith("-v1")


def test_bracket_table_from_dict_rejects_missing_filing_status() -> None:
    bt = reference_bracket_table(2026)
    wire = _bracket_table_to_wire(bt)
    del wire["standard_deduction"]["single"]
    with pytest.raises(TableError, match="standard_deduction"):
        BracketTable.from_dict(wire)


def test_bracket_table_requires_open_ended_top_bracket() -> None:
    with pytest.raises(TableError, match="infinity"):
        BracketTable(
            year=2026,
            ordinary_brackets={
                fs: [(10_000.0, 0.10), (50_000.0, 0.22)]  # no inf top -> invalid
                for fs in ("single", "married_joint", "married_separate", "head_of_household")
            },
            standard_deduction=dict.fromkeys(
                ("single", "married_joint", "married_separate", "head_of_household"), 15_000.0
            ),
            additional_std_deduction_per_senior=dict.fromkeys(
                ("single", "married_joint", "married_separate", "head_of_household"), 2_000.0
            ),
            senior_bonus_deduction_per_senior=6_000.0,
            senior_bonus_phaseout=dict.fromkeys(
                ("single", "married_joint", "married_separate", "head_of_household"),
                (75_000.0, 0.06),
            ),
            ltcg_breakpoints=dict.fromkeys(
                ("single", "married_joint", "married_separate", "head_of_household"),
                (48_350.0, 533_400.0),
            ),
            niit_threshold=dict.fromkeys(
                ("single", "married_joint", "married_separate", "head_of_household"), 200_000.0
            ),
            ss_provisional_thresholds=dict.fromkeys(
                ("single", "married_joint", "married_separate", "head_of_household"),
                (25_000.0, 34_000.0),
            ),
        )


def test_total_deduction_phases_out_senior_bonus() -> None:
    bt = reference_bracket_table(2026)
    low = bt.total_deduction("single", itemized=None, n_seniors=1, magi=50_000.0)
    high = bt.total_deduction("single", itemized=None, n_seniors=1, magi=200_000.0)
    assert low > high  # the $6k bonus phases out at high MAGI


def test_senior_bonus_is_not_given_to_married_separate_filers() -> None:
    # IRS fact sheet on the deduction for seniors: taxpayers must "file jointly
    # if married, to claim the deduction".
    bt = reference_bracket_table(2026)
    deduction = bt.total_deduction("married_separate", itemized=None, n_seniors=1, magi=50_000.0)
    assert deduction == pytest.approx(16_100.0 + 1_650.0)


def test_senior_bonus_ends_after_tax_year_2028() -> None:
    # Same fact sheet: "Effective for 2025 through 2028".
    assert reference_bracket_table(2028).senior_bonus_deduction_per_senior == 6_000.0
    later = reference_bracket_table(2029)
    assert later.senior_bonus_deduction_per_senior == 0.0
    assert later.table_version != reference_bracket_table(2028).table_version
    assert later.total_deduction("single", itemized=None, n_seniors=1, magi=50_000.0) == (
        later.standard_deduction["single"] + later.additional_std_deduction_per_senior["single"]
    )

    # One table can serve the later years of a plan: the year being computed decides.
    bt = reference_bracket_table(2026)
    base = bt.standard_deduction["single"] + bt.additional_std_deduction_per_senior["single"]
    in_2028 = bt.total_deduction("single", itemized=None, n_seniors=1, magi=50_000.0, tax_year=2028)
    in_2029 = bt.total_deduction("single", itemized=None, n_seniors=1, magi=50_000.0, tax_year=2029)
    assert in_2028 == base + 6_000.0
    assert in_2029 == base
