# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Tax-aware withdrawal sequencing (educational).

Given a gross cash need and a de-identified portfolio (taxable / traditional /
roth balances), produce a tax-efficient withdrawal plan: satisfy any Required
Minimum Distribution from the traditional account first, then draw taxable →
traditional → roth, and estimate the tax on each leg.

The tax model is a **documented simplification for planning illustration, not tax
advice**: US federal only, progressive ordinary brackets + standard deduction
(traditional withdrawals + other ordinary income), long-term capital gains at
0/15/20% on an assumed gain fraction of taxable-account draws, and zero tax on
roth. Bracket figures come from the illustrative reference tables in
``tables.py``; verify against current IRS tables for real use. Pure +
deterministic; no I/O.
"""

from __future__ import annotations

import math
from typing import Any, Literal

from .state_tax import (
    IncomeSource,
    StateResidencyChange,
    estimate_state_income_tax_components,
    reference_state_tax_rule,
    state_code_for_year,
    state_tax_notes,
)
from .tables import DEFAULT_TAX_YEAR, FilingStatus, TableError, reference_bracket_table

AccountType = Literal["taxable", "traditional", "roth"]

_FILING_STATUSES: tuple[FilingStatus, ...] = (
    "single",
    "married_joint",
    "married_separate",
    "head_of_household",
)


class InfeasiblePlanError(ValueError):
    """A well-formed plan that cannot be satisfied (e.g. balances < need)."""


#: Assumed fraction of a taxable-account withdrawal that is long-term capital
#: gain (the rest is return of basis, untaxed). Illustrative.
_TAXABLE_GAIN_FRACTION = 0.5
TAXABLE_WITHDRAWAL_GAIN_FRACTION = _TAXABLE_GAIN_FRACTION

#: Default RMD start age for age-only callers. Birth-year-aware callers should
#: use :func:`rmd_start_age`.
_RMD_START_AGE = 73
RMD_START_AGE_POLICY_VERSION = "secure2.0-goodfaith-73-per-89FR58644"

# APPLICABLE AGE, 1959 COHORT - status as of 2026-07-07:
# SECURE 2.0 §107 drafting error makes both 73 and 75 arguably apply to
# individuals born in 1959. The 2024 final RMD regs (89 FR 58886) reserved
# this issue; the 2024 proposed regs (89 FR 58644) propose age 73. No final
# regulation has been issued. Per IRS Announcements 2025-2 and 2026-7,
# taxpayers must apply a reasonable, good-faith interpretation in the
# interim. This kernel returns 73 for the 1959 cohort as that good-faith
# interpretation, consistent with the proposed regs. Revisit on issuance
# of final regs. Announcement 2026-7's delayed-applicability language covers
# future final regs amending §§1.401(a)(9)-4, -5, and -6; the 1959 applicable-age
# fix sits in a different reserved/proposed section, with no final regulation
# issued as of this policy date. policy_version:
# "secure2.0-goodfaith-73-per-89FR58644".
RmdStartAge = int | float

#: IRS Uniform Lifetime Table (Treas. Reg. §1.401(a)(9)-9(c), 2022+), ages
#: 72..120. Below 72 uses the age-72 row; 120 is the "120 and older" row.
_RMD_FACTORS: dict[int, float] = {
    72: 27.4,
    73: 26.5,
    74: 25.5,
    75: 24.6,
    76: 23.7,
    77: 22.9,
    78: 22.0,
    79: 21.1,
    80: 20.2,
    81: 19.4,
    82: 18.5,
    83: 17.7,
    84: 16.8,
    85: 16.0,
    86: 15.2,
    87: 14.4,
    88: 13.7,
    89: 12.9,
    90: 12.2,
    91: 11.5,
    92: 10.8,
    93: 10.1,
    94: 9.5,
    95: 8.9,
    96: 8.4,
    97: 7.8,
    98: 7.3,
    99: 6.8,
    100: 6.4,
    101: 6.0,
    102: 5.6,
    103: 5.2,
    104: 4.9,
    105: 4.6,
    106: 4.3,
    107: 4.1,
    108: 3.9,
    109: 3.7,
    110: 3.5,
    111: 3.4,
    112: 3.3,
    113: 3.1,
    114: 3.0,
    115: 2.9,
    116: 2.8,
    117: 2.7,
    118: 2.5,
    119: 2.3,
    120: 2.0,
}
_RMD_TABLE_FIRST_AGE = 72
_RMD_TABLE_LAST_AGE = 120


def _require_whole_age(age: object) -> int:
    """Coerce a whole-number age; reject bools and non-integers at runtime."""
    if (
        isinstance(age, bool)
        or not isinstance(age, (int, float))
        or not math.isfinite(age)
        or age != int(age)
    ):
        raise ValueError(f"age must be a whole number; got {age!r}")
    return int(age)


def _rmd_factor(age: int) -> float:
    age = _require_whole_age(age)
    if age <= _RMD_TABLE_FIRST_AGE:
        return _RMD_FACTORS[_RMD_TABLE_FIRST_AGE]
    if age >= _RMD_TABLE_LAST_AGE:
        return _RMD_FACTORS[_RMD_TABLE_LAST_AGE]
    return _RMD_FACTORS[age]


#: Public alias — the SECURE 2.0 age at which RMDs begin.
RMD_START_AGE = _RMD_START_AGE


def rmd_start_age(birth_year: int | None = None) -> RmdStartAge:
    """RMD applicable age under the engine's SECURE/SECURE 2.0 policy.

    ``None`` preserves the legacy age-only tool contract and returns 73. With a
    birth year, the policy follows the 2024 final-regulation table and the 1959
    good-faith interpretation documented in ``RMD_START_AGE_POLICY_VERSION``.

    The public-safe contract uses year of birth, not date of birth. Therefore a
    1949 input cannot distinguish the pre-July-1 cohort; this function applies
    the year-level planning convention of age 72 for 1949 and 1950.
    """
    if birth_year is None:
        return RMD_START_AGE
    if isinstance(birth_year, bool) or not isinstance(birth_year, int):
        raise ValueError(f"birthYear must be a whole number; got {birth_year!r}")
    if birth_year < 1900 or birth_year > 2200:
        raise ValueError(f"birthYear must be a plausible year; got {birth_year!r}")
    if birth_year <= 1948:
        return 70.5
    if birth_year <= 1950:
        return 72
    if birth_year <= 1959:
        return 73
    return 75


def rmd_factor(age: int) -> float:
    """IRS Uniform Lifetime Table distribution period for ``age`` (rows 72..120; clamped at both ends).

    ``age`` must be a whole number. A float such as ``73.0`` is accepted; a
    non-integer such as ``73.5`` raises ``ValueError`` rather than ``KeyError``.
    """
    return _rmd_factor(age)


def ordinary_brackets(
    filing_status: FilingStatus, *, year: int = DEFAULT_TAX_YEAR
) -> list[tuple[float, float]]:
    """Progressive ordinary brackets ``(upper_bound, rate)`` in taxable-income space."""
    return reference_bracket_table(year).brackets_for(filing_status)


def standard_deduction(filing_status: FilingStatus, *, year: int = DEFAULT_TAX_YEAR) -> float:
    """Standard deduction for ``filing_status`` (illustrative current basis)."""
    return reference_bracket_table(year).standard_deduction[filing_status]


def ordinary_tax(
    income: float,
    filing_status: FilingStatus,
    *,
    brackets: list[tuple[float, float]] | None = None,
    std_deduction: float | None = None,
    year: int = DEFAULT_TAX_YEAR,
) -> float:
    """Progressive federal ordinary tax after the standard deduction.

    ``brackets`` and ``std_deduction`` override the engine's built-in figures so a
    caller can inject a snapshot-able table (the composite Roth/IRMAA analysis
    does this); both default to the built-in current-basis values.
    """
    if brackets is None or std_deduction is None:
        table = reference_bracket_table(year)
        ded = table.standard_deduction[filing_status] if std_deduction is None else std_deduction
        brk = table.brackets_for(filing_status) if brackets is None else brackets
    else:
        ded = std_deduction
        brk = brackets
    taxable = max(0.0, income - ded)
    tax = 0.0
    lower = 0.0
    for upper, rate in brk:
        if taxable <= lower:
            break
        slice_top = min(taxable, upper)
        tax += (slice_top - lower) * rate
        lower = upper
    return tax


def _ltcg_tax(
    gains: float,
    ordinary_income: float,
    filing_status: FilingStatus,
    *,
    year: int,
) -> float:
    """LTCG tax on ``gains`` stacked on top of taxable ordinary income.

    ``ordinary_income`` is gross. The standard deduction comes off it first, and
    any deduction it leaves unused shelters the gain, the same order
    ``income_model.federal_picture`` uses.
    """
    if gains <= 0:
        return 0.0
    # Imported here because income_model imports this module.
    from .income_model import stacked_ltcg_tax

    table = reference_bracket_table(year)
    deduction = table.standard_deduction[filing_status]
    ordinary = max(0.0, ordinary_income)
    taxable_gains = max(0.0, gains - max(0.0, deduction - ordinary))
    return stacked_ltcg_tax(
        max(0.0, ordinary - deduction), taxable_gains, table.ltcg_breakpoints[filing_status]
    )


def ltcg_tax(
    gains: float,
    ordinary_income: float,
    filing_status: FilingStatus,
    *,
    year: int = DEFAULT_TAX_YEAR,
) -> float:
    """Long-term capital-gain tax using the shared planning bracket table."""
    return _ltcg_tax(gains, ordinary_income, filing_status, year=year)


def tax_aware_withdrawal(
    *,
    year: int,
    filing_status: str,
    accounts: list[dict[str, Any]],
    gross_need: float,
    age: int,
    other_taxable_income: float,
    birth_year: int | None = None,
    state: str | None = None,
    residency_change: StateResidencyChange | None = None,
    projection_year: int | None = None,
) -> dict[str, Any]:
    """Return the tax-aware withdrawal plan. Raises ``ValueError`` on bad input.

    ``year`` selects the reference tables. A year with none registered gets the
    newest registered before it: ``taxTableYear`` (and ``stateTaxTableYear`` when
    a state is given) report the year used. Ordering: RMD from traditional
    first, then taxable → traditional → roth.
    """
    if filing_status not in _FILING_STATUSES:
        raise ValueError(f"filingStatus must be one of {', '.join(_FILING_STATUSES)}")
    status: FilingStatus = filing_status
    if gross_need < 0:
        raise ValueError("grossNeed must be non-negative")
    try:
        tax_table = reference_bracket_table(year)
    except TableError as exc:
        raise ValueError(str(exc)) from exc

    balances: dict[str, float] = {"taxable": 0.0, "traditional": 0.0, "roth": 0.0}
    for account in accounts:
        acct_type = account.get("type")
        if acct_type not in balances:
            raise ValueError(f"account type must be taxable/traditional/roth; got {acct_type!r}")
        balance = account.get("balance", 0.0)
        if not isinstance(balance, (int, float)) or isinstance(balance, bool) or balance < 0:
            raise ValueError(f"account balance must be a non-negative number; got {balance!r}")
        balances[acct_type] += float(balance)

    withdrawn: dict[str, float] = {"taxable": 0.0, "traditional": 0.0, "roth": 0.0}
    remaining = gross_need

    # 1. RMD from traditional (mandatory) — counts toward the need.
    start_age = rmd_start_age(birth_year)
    rmd = balances["traditional"] / _rmd_factor(age) if age >= start_age else 0.0
    rmd_draw = min(rmd, balances["traditional"])
    withdrawn["traditional"] += rmd_draw
    balances["traditional"] -= rmd_draw
    remaining -= rmd_draw

    # 2. Fill the remaining need: taxable → traditional → roth.
    for acct_type in ("taxable", "traditional", "roth"):
        if remaining <= 1e-9:
            break
        draw = min(remaining, balances[acct_type])
        withdrawn[acct_type] += draw
        balances[acct_type] -= draw
        remaining -= draw

    if remaining > 1e-6:
        raise InfeasiblePlanError(
            f"insufficient account balances to meet grossNeed of {gross_need:,.0f}; "
            f"short by {remaining:,.0f}"
        )

    # 3. Taxes. Traditional is ordinary income (marginal, stacked on other income);
    #    taxable account's assumed gain fraction is LTCG; roth is tax-free.
    base = other_taxable_income
    trad = withdrawn["traditional"]
    tax_traditional = ordinary_tax(base + trad, status, year=year) - ordinary_tax(
        base, status, year=year
    )
    gains = withdrawn["taxable"] * _TAXABLE_GAIN_FRACTION
    tax_taxable = _ltcg_tax(gains, base + trad, status, year=year)

    tax_by_type = {"taxable": tax_taxable, "traditional": tax_traditional, "roth": 0.0}
    state_by_type = {"taxable": 0.0, "traditional": 0.0, "roth": 0.0}
    state_meta: dict[str, Any] | None = None
    state_code = state_code_for_year(
        base_state=state,
        residency_change=residency_change,
        year=year if projection_year is None else projection_year,
    )
    if state_code is not None:
        try:
            state_rule = reference_state_tax_rule(state_code, year)
        except TableError as exc:
            raise ValueError(str(exc)) from exc
        if state_rule is None:
            state_meta = {
                "stateCode": state_code,
                "stateTaxModeled": False,
                "stateTax": 0.0,
                "stateTaxTableYear": None,
                "stateTaxTableVersion": None,
                "stateTaxTableSource": None,
                "stateTaxTableLastVerified": None,
                "stateTaxNotes": [
                    f"No reference state-tax rule registered for {state_code}; state tax is not modeled."
                ],
            }
        else:
            state_components: list[tuple[str, IncomeSource, float]] = [
                ("taxable", "taxable_gain", gains),
                ("traditional", "traditional_distribution", trad),
                ("roth", "roth_distribution", withdrawn["roth"]),
            ]
            state_estimates = estimate_state_income_tax_components(
                state_rule,
                state_components,
                age=age,
                filing_status=status,
                total_income=max(0.0, other_taxable_income) + trad + gains,
                baseline_taxable_income=max(0.0, other_taxable_income),
            )
            for acct_type in ("taxable", "traditional", "roth"):
                estimate = state_estimates.get(acct_type)
                state_by_type[acct_type] = estimate.tax if estimate is not None else 0.0
            state_total = sum(state_by_type.values())
            state_meta = {
                "stateCode": state_code,
                "stateTaxModeled": True,
                "stateTax": round(state_total, 2),
                "stateTaxTableYear": state_rule.tax_year,
                "stateTaxTableVersion": state_rule.table_version,
                "stateTaxTableSource": state_rule.source,
                "stateTaxTableLastVerified": state_rule.last_verified,
                "stateTaxNotes": list(state_tax_notes(state_rule, tuple(state_estimates.values()))),
            }
    rows = [
        {
            "type": acct_type,
            "gross": round(withdrawn[acct_type], 2),
            "tax": round(tax_by_type[acct_type] + state_by_type[acct_type], 2),
            **(
                {
                    "federalTax": round(tax_by_type[acct_type], 2),
                    "stateTax": round(state_by_type[acct_type], 2),
                }
                if state_meta is not None
                else {}
            ),
        }
        for acct_type in ("taxable", "traditional", "roth")
        if withdrawn[acct_type] > 0
    ]
    total_tax = tax_taxable + tax_traditional + sum(state_by_type.values())
    total_gross = sum(withdrawn.values())
    effective_rate = total_tax / total_gross if total_gross > 0 else 0.0
    result: dict[str, Any] = {
        "withdrawals": rows,
        "totalTax": round(total_tax, 2),
        "effectiveRate": round(effective_rate, 4),
        "federalTax": round(tax_taxable + tax_traditional, 2),
        "rmdStartAge": start_age,
        "rmdStartAgePolicyVersion": RMD_START_AGE_POLICY_VERSION,
        "taxTableYear": tax_table.year,
        "taxTableVersion": tax_table.table_version,
        "taxTableSource": tax_table.source,
        "taxTableLastVerified": tax_table.last_verified,
        "rmdSatisfied": withdrawn["traditional"] + 1e-6 >= rmd,
    }
    if state_meta is not None:
        result.update(state_meta)
    return result


__all__ = [
    "RMD_START_AGE",
    "RMD_START_AGE_POLICY_VERSION",
    "RmdStartAge",
    "FilingStatus",
    "InfeasiblePlanError",
    "ordinary_brackets",
    "ordinary_tax",
    "ltcg_tax",
    "rmd_factor",
    "rmd_start_age",
    "standard_deduction",
    "TAXABLE_WITHDRAWAL_GAIN_FRACTION",
    "tax_aware_withdrawal",
]
