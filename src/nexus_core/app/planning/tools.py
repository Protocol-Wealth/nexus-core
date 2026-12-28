# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Planning tool handlers + registry.

Each handler takes the parsed request body (a ``dict``) and returns the response
payload (a ``dict``) — the gateway adds ``contractVersion`` and maps exceptions
to HTTP status codes. Handlers validate their own inputs and raise
:class:`PlanningInputError` (400) / :class:`PlanningInfeasibleError` (422) with
human-readable messages (the consumer shows them verbatim).

Tools that need data providers (e.g. ``correlation_matrix`` and
``capital_market_assumptions`` need market data) are bound to them by
:func:`build_tool_handlers`, so the registry is constructed per-app with its
dependencies injected. Tool ids are the wire contract and must match the consumer
exactly; the gateway 404s ids that aren't registered.
"""

from __future__ import annotations

import math
import secrets
import statistics
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, DecimalException
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

from ... import __version__
from ...data.providers import MarketDataProvider
from ...disclaimers import FULL
from ...engine.planning import (
    Direction,
    EducationStudentCase,
    GlidePathShape,
    GuardrailParams,
    IncomeStream,
    InfeasiblePlanError,
    LongTermCareShock,
    MwrCashFlow,
    SocialSecurityIncome,
    SolveResult,
    StateResidencyChange,
    TwrPeriod,
    analyze_goals,
    analyze_roth_conversion,
    bracket_headroom,
    budget_pacing_projection,
    cash_reserve_analysis,
    cashflow_planning_bridge,
    compute_glide_path,
    correlation_matrix,
    education_funding,
    education_result_to_wire,
    fire,
    historical_blend,
    household_alm_snapshot,
    household_social_security_benefits,
    income_layering,
    inherited_ira_analysis,
    irmaa_headroom,
    ltc_shock_schedule,
    ltc_shock_summary,
    make_ltc_shock,
    monte_carlo_decumulation,
    performance_analysis,
    portfolio_xray,
    project_cash_flow,
    rebalance,
    reference_bracket_table,
    reference_education_vehicle_rules,
    reference_irmaa_table,
    reference_state_rule,
    regime_conditioned_swr,
    risk_metrics,
    risk_profile_score,
    rmd,
    roth_conversion,
    sequence_conversions,
    sequence_of_returns_stress,
    social_security_claiming,
    solve_integer_monotone,
    solve_monotone,
    tax_aware_trim_preview,
    tax_aware_withdrawal,
    tax_location_scorecard,
)
from ...engine.planning.case import (
    PlanningContract,
    PlanningContractError,
    engine_filing_status,
)
from ...engine.planning.regime import (
    path_cache_key,
    seed_from_cache_key,
    to_generic_regime,
    transition_matrix,
)
from ...engine.planning.roth_analysis import irmaa_premium_year
from ...engine.planning.tables import (
    DEFAULT_TAX_YEAR,
    AcaSituation,
    BracketTable,
    IrmaaTable,
    StateConversionRule,
    TableError,
)
from ...engine.planning.tax import FilingStatus
from ...engine.regime import RegimeEngine
from .contract import PlanningInfeasibleError, PlanningInputError
from .household import household_request
from .report import assemble_report, assemble_wealth_roadmap
from .universe import ASSET_UNIVERSE, proxy_tickers, universe_ids

_MAX_SEED = 2**31 - 1
_MC_MAX_PATHS = 50000
# DoS bounds (SECURITY-AUDIT-2026-06-09 H8): the public, unauthenticated
# monte_carlo surface allocated a (paths, years, n_assets) float64 array and
# ran O(n^2) correlation + O(n^3) Cholesky on an UNBOUNDED asset count, so a
# tiny request body amplified to a multi-GB allocation. Cap the asset count
# (bounds n for every tool that builds a correlation matrix) and bound the
# combined simulation-array cell count.
_MAX_ASSET_CLASSES = 64
_MC_MAX_CELLS = 50_000_000  # paths * years * n_assets float64 -> <= ~400 MB
_RETURN_MODELS = (
    "multivariate_normal",
    "student_t",
    "block_bootstrap",
    "markov_regime",
    "emf_regime",
)
_SPEND_SCHEDULE_MODES = frozenset({"delta", "override", "one_time"})
_LTC_SHOCK_ALLOWED = {"onsetAge", "annualCost", "durationYears", "costInflation"}
_GOAL_TIER_PRIORITIES = {"need": 10, "want": 50, "wish": 90}
_OPAQUE_REF_ALLOWED_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-"
)

# ── Goal solver (solve_goal) ─────────────────────────────────────────────────
# A fixed seed pins the success curve across search iterations (an unseeded MC
# redraws paths each call → a noisy curve that makes bisection oscillate); it
# mirrors the pinned SOLVE_SEED the prior BFF-side spend solver used.
_SOLVE_SEED = 4242421
# Reduced paths during the search; one full-paths confirmation runs at the
# solved value (the full run is the authoritative reported success).
_SOLVE_PATHS = 2000
_SOLVE_FOR = (
    "annual_spend",
    "annual_contribution",
    "savings_rate",
    "retirement_age",
    "initial_savings",
)


@dataclass(frozen=True)
class _SpendScheduleEntry:
    mode: str
    start_age: int
    end_age: int
    amount: float
    cola_rate: float


ToolHandler = Callable[[dict[str, Any]], dict[str, Any]]

_DEFAULT_LOOKBACK_DAYS = 1260  # ~5 trading years
_HISTORICAL_BLEND_LOOKBACK_DAYS = 3650  # ~10 trading years
_MIN_LOOKBACK_DAYS = 30
_MAX_LOOKBACK_DAYS = 3650
_TRADING_DAYS = 252.0


def _require(body: dict[str, Any], key: str) -> Any:
    if key not in body:
        raise PlanningInputError(f"missing required field '{key}'")
    return body[key]


def _as_int(body: dict[str, Any], key: str) -> int:
    value = _require(body, key)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value != int(value)
    ):
        raise PlanningInputError(f"field '{key}' must be a whole number; got {value!r}")
    return int(value)


def _optional_int(body: dict[str, Any], key: str) -> int | None:
    if key not in body or body[key] is None:
        return None
    value = body[key]
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value != int(value)
    ):
        raise PlanningInputError(f"field '{key}' must be a whole number; got {value!r}")
    return int(value)


def _as_number(body: dict[str, Any], key: str) -> float:
    value = _require(body, key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanningInputError(f"field '{key}' must be a number; got {value!r}")
    return float(value)


def _finite_number(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanningInputError(f"{field} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise PlanningInputError(f"{field} must be finite")
    return number


def _as_str(body: dict[str, Any], key: str) -> str:
    value = _require(body, key)
    if not isinstance(value, str):
        raise PlanningInputError(f"field '{key}' must be a string; got {value!r}")
    return value


def _optional_state_code(body: dict[str, Any], key: str) -> str | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) != 2 or not value.isalpha():
        raise PlanningInputError(f"{key} must be a 2-letter state code or omitted")
    return value.upper()


def _optional_residency_change(body: dict[str, Any]) -> StateResidencyChange | None:
    value = body.get("residencyChange")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise PlanningInputError("residencyChange must be an object or omitted")
    allowed = {"year", "from", "to"}
    extra = set(value) - allowed
    if extra:
        raise PlanningInputError(
            f"residencyChange only accepts {', '.join(sorted(allowed))}; got {sorted(extra)}"
        )
    for key in allowed:
        if key not in value:
            raise PlanningInputError(f"residencyChange missing required field '{key}'")
    if (
        isinstance(value["year"], bool)
        or not isinstance(value["year"], (int, float))
        or value["year"] != int(value["year"])
    ):
        raise PlanningInputError("residencyChange.year must be a whole number")
    for key in ("from", "to"):
        if not isinstance(value[key], str) or len(value[key]) != 2 or not value[key].isalpha():
            raise PlanningInputError(f"residencyChange.{key} must be a 2-letter state code")
    return StateResidencyChange(
        year=int(value["year"]),
        from_state=value["from"].upper(),
        to_state=value["to"].upper(),
    )


def _as_str_list(body: dict[str, Any], key: str) -> list[str]:
    value = _require(body, key)
    if not isinstance(value, list) or not value or not all(isinstance(x, str) for x in value):
        raise PlanningInputError(f"field '{key}' must be a non-empty list of strings")
    return value


def _as_num_list(body: dict[str, Any], key: str) -> list[float]:
    value = _require(body, key)
    if (
        not isinstance(value, list)
        or not value
        or any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in value)
    ):
        raise PlanningInputError(f"field '{key}' must be a non-empty list of numbers")
    return [float(x) for x in value]


def _as_finite_num_list(body: dict[str, Any], key: str) -> list[float]:
    value = _require(body, key)
    if not isinstance(value, list) or not value:
        raise PlanningInputError(f"field '{key}' must be a non-empty list of numbers")
    return [_finite_number(item, f"{key}[{index}]") for index, item in enumerate(value)]


def _fetch_aligned_returns(
    market: MarketDataProvider,
    tickers_by_id: dict[str, str],
    *,
    lookback: int,
    as_of: str | None = None,
) -> tuple[dict[str, list[float]], str]:
    """Fetch daily closes per asset, align on common dates, build log returns.

    Returns ``(log_returns_by_id, latest_aligned_iso_date)``. When ``as_of`` is
    given, only closes on/before that ISO date are used. Raises
    :class:`PlanningInfeasibleError` when an asset lacks history or the series do
    not overlap enough to estimate.
    """
    closes_by_id: dict[str, dict[str, float]] = {}
    for asset_id, ticker in tickers_by_id.items():
        bars = market.get_price_history(ticker, days=lookback, interval="1d")
        # Key by calendar DATE (not the full timestamp). Asset classes route to
        # different providers whose daily-bar timestamps differ in format and
        # time-of-day (a crypto source emits "...T00:00:00Z"; an equity source
        # emits a bare date or a market-close time). A full-timestamp
        # set-intersection then shares almost no keys, so mixing BTC-USD with
        # NYSE ETFs — and the default universe, which includes bitcoin — raised
        # "not enough overlapping dates". Date-keying aligns on common trading
        # days (crypto weekends simply fall out against the equity calendar).
        closes = {b.timestamp[:10]: float(b.close) for b in bars if b.close and b.close > 0}
        if as_of is not None:
            closes = {d: c for d, c in closes.items() if d <= as_of}
        if len(closes) < 3:
            raise PlanningInfeasibleError(f"insufficient price history for '{asset_id}' ({ticker})")
        closes_by_id[asset_id] = closes

    common_dates = set.intersection(*(set(c) for c in closes_by_id.values()))
    if len(common_dates) < 3:
        raise PlanningInfeasibleError(
            "not enough overlapping dates across the requested asset classes"
        )
    dates = sorted(common_dates)

    returns_by_id: dict[str, list[float]] = {}
    for asset_id, closes in closes_by_id.items():
        series = [closes[d] for d in dates]
        returns_by_id[asset_id] = [
            math.log(series[k] / series[k - 1]) for k in range(1, len(series))
        ]
    return returns_by_id, dates[-1][:10]


def _fetch_aligned_monthly_returns(
    market: MarketDataProvider,
    tickers_by_id: dict[str, str],
    *,
    lookback: int,
    as_of: str | None = None,
) -> tuple[dict[str, list[float]], list[str], str]:
    """Fetch daily closes, align common month-ends, and build simple monthly returns."""

    month_closes_by_id: dict[str, dict[str, tuple[str, float]]] = {}
    for asset_id, ticker in tickers_by_id.items():
        bars = sorted(
            market.get_price_history(ticker, days=lookback, interval="1d"),
            key=lambda b: b.timestamp,
        )
        month_closes: dict[str, tuple[str, float]] = {}
        for bar in bars:
            date = bar.timestamp[:10]
            if len(date) < 10 or date[4] != "-" or date[7] != "-":
                continue
            if as_of is not None and date > as_of:
                continue
            if not bar.close or bar.close <= 0:
                continue
            month_closes[date[:7]] = (date, float(bar.close))
        if len(month_closes) < 4:
            raise PlanningInfeasibleError(
                f"insufficient monthly price history for '{asset_id}' ({ticker})"
            )
        month_closes_by_id[asset_id] = month_closes

    common_months = set.intersection(*(set(c) for c in month_closes_by_id.values()))
    if len(common_months) < 4:
        raise PlanningInfeasibleError(
            "not enough overlapping monthly history across the requested asset classes"
        )
    months = sorted(common_months)

    returns_by_id: dict[str, list[float]] = {}
    for asset_id, closes in month_closes_by_id.items():
        series = [closes[month][1] for month in months]
        returns_by_id[asset_id] = [series[k] / series[k - 1] - 1.0 for k in range(1, len(series))]

    final_month = months[-1]
    resolved_as_of = min(closes[final_month][0] for closes in month_closes_by_id.values())
    return returns_by_id, months[1:], resolved_as_of


def _validate_iso_date(value: str, field: str) -> str:
    """Validate a YYYY-MM-DD date string for lexical date comparisons."""

    if (
        len(value) != 10
        or value[4] != "-"
        or value[7] != "-"
        or not value[:4].isdigit()
        or not value[5:7].isdigit()
        or not value[8:10].isdigit()
    ):
        raise PlanningInputError(f"{field} must be a YYYY-MM-DD date string")
    month = int(value[5:7])
    day = int(value[8:10])
    if not 1 <= month <= 12 or not 1 <= day <= 31:
        raise PlanningInputError(f"{field} must be a valid YYYY-MM-DD date string")
    return value


def glide_path_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``glide_path`` — equity weight by age across the planning horizon."""
    start = _as_number(body, "startEquityWeight")
    end = _as_number(body, "endEquityWeight")
    shape = _as_str(body, "shape")
    try:
        path = compute_glide_path(
            current_age=_as_int(body, "currentAge"),
            retirement_age=_as_int(body, "retirementAge"),
            horizon_age=_as_int(body, "horizonAge"),
            start_equity_weight=start,
            end_equity_weight=end,
            shape=cast(GlidePathShape, shape),
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc
    return {"equityWeightByAge": {str(age): round(weight, 4) for age, weight in path.items()}}


def tax_aware_withdrawal_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``tax_aware_withdrawal`` — RMD-first, tax-efficient withdrawal sequencing."""
    accounts = _require(body, "accounts")
    if not isinstance(accounts, list) or not accounts:
        raise PlanningInputError("accounts must be a non-empty list")
    other = body.get("otherTaxableIncome", 0)
    if isinstance(other, bool) or not isinstance(other, (int, float)):
        raise PlanningInputError("otherTaxableIncome must be a number")
    try:
        return tax_aware_withdrawal(
            year=_as_int(body, "year"),
            filing_status=_as_str(body, "filingStatus"),
            accounts=accounts,
            gross_need=_as_number(body, "grossNeed"),
            age=_as_int(body, "age"),
            other_taxable_income=float(other),
            birth_year=_optional_int(body, "birthYear"),
            state=_optional_state_code(body, "state"),
            residency_change=_optional_residency_change(body),
            projection_year=_optional_int(body, "projectionYear"),
        )
    except InfeasiblePlanError as exc:
        raise PlanningInfeasibleError(str(exc)) from exc
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


_FILING_STATUSES: tuple[FilingStatus, ...] = (
    "single",
    "married_joint",
    "married_separate",
    "head_of_household",
)
_FILING_STATUS_BY_VALUE: dict[str, FilingStatus] = {status: status for status in _FILING_STATUSES}


def _as_filing_status(body: dict[str, Any]) -> FilingStatus:
    filing = _as_str(body, "filingStatus")
    filing_status = _FILING_STATUS_BY_VALUE.get(filing)
    if filing_status is None:
        raise PlanningInputError(f"filingStatus must be one of {', '.join(_FILING_STATUSES)}")
    return filing_status


_INHERITED_IRA_BENEFICIARY_TYPES = (
    "spouse",
    "minor_child_of_decedent",
    "disabled",
    "chronically_ill",
    "not_more_than_10_years_younger",
    "other_designated_beneficiary",
    "non_designated_beneficiary",
)


def roth_conversion_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``roth_conversion`` — convert-now vs. leave-pre-tax after-tax comparison."""
    filing_status = _as_filing_status(body)
    taxes_from = body.get("taxesPaidFromConversion", False)
    if not isinstance(taxes_from, bool):
        raise PlanningInputError("taxesPaidFromConversion must be a boolean")
    year = _optional_int(body, "year")
    try:
        return roth_conversion(
            current_taxable_income=_as_number(body, "currentTaxableIncome"),
            filing_status=filing_status,
            conversion_amount=_as_number(body, "conversionAmount"),
            growth_rate=_as_number(body, "growthRate"),
            years=_as_int(body, "years"),
            retirement_marginal_rate=_as_number(body, "retirementMarginalRate"),
            taxes_paid_from_conversion=taxes_from,
            year=DEFAULT_TAX_YEAR if year is None else year,
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def sequence_of_returns_stress_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``sequence_of_returns_stress`` — ordering effect on a fixed return set."""
    try:
        return sequence_of_returns_stress(
            initial_balance=_as_number(body, "initialBalance"),
            net_spend_by_year=_as_num_list(body, "netSpendByYear"),
            annual_returns=_as_num_list(body, "annualReturns"),
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def rmd_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``rmd`` — required minimum distribution for a traditional account."""
    try:
        return rmd(
            age=_as_int(body, "age"),
            balance=_as_number(body, "balance"),
            birth_year=_optional_int(body, "birthYear"),
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def tax_bracket_headroom_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``tax_bracket_headroom`` — marginal bracket + room before the next rate."""
    filing_status = _as_filing_status(body)
    target = body.get("targetRate")
    if target is not None and (isinstance(target, bool) or not isinstance(target, (int, float))):
        raise PlanningInputError("targetRate must be a number or omitted")
    year = _optional_int(body, "year")
    try:
        return bracket_headroom(
            taxable_income=_as_number(body, "taxableIncome"),
            filing_status=filing_status,
            target_rate=float(target) if target is not None else None,
            year=DEFAULT_TAX_YEAR if year is None else year,
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def inherited_ira_analysis_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``inherited_ira_analysis`` — inherited IRA 10-year strategy comparison."""
    allowed = {
        "contractVersion",
        "inheritedBalance",
        "beneficiaryOrdinaryIncome",
        "beneficiaryOrdinaryIncomeByYear",
        "filingStatus",
        "taxYear",
        "yearsRemaining",
        "annualReturn",
        "taxableDistributionRatio",
        "beneficiaryType",
        "beneficiaryAge",
        "decedentAge",
        "targetRate",
    }
    extra = set(body) - allowed
    if extra:
        raise PlanningInputError(
            f"inherited_ira_analysis only accepts {', '.join(sorted(allowed))}; got {sorted(extra)}"
        )
    filing_status = _as_filing_status(body)
    beneficiary_type = str(body.get("beneficiaryType", "other_designated_beneficiary"))
    if beneficiary_type not in _INHERITED_IRA_BENEFICIARY_TYPES:
        raise PlanningInputError(
            "beneficiaryType must be one of " + ", ".join(_INHERITED_IRA_BENEFICIARY_TYPES)
        )
    income_by_year = (
        _as_finite_num_list(body, "beneficiaryOrdinaryIncomeByYear")
        if "beneficiaryOrdinaryIncomeByYear" in body
        else None
    )
    tax_year = _optional_int(body, "taxYear")
    years_remaining = _optional_int(body, "yearsRemaining")
    try:
        return inherited_ira_analysis(
            inherited_balance=_as_number(body, "inheritedBalance"),
            beneficiary_ordinary_income=_as_number(body, "beneficiaryOrdinaryIncome"),
            beneficiary_ordinary_income_by_year=income_by_year,
            filing_status=filing_status,
            tax_year=DEFAULT_TAX_YEAR if tax_year is None else tax_year,
            years_remaining=10 if years_remaining is None else years_remaining,
            annual_return=_optional_number(body, "annualReturn", 0.0),
            taxable_distribution_ratio=_optional_number(body, "taxableDistributionRatio", 1.0),
            beneficiary_type=beneficiary_type,  # type: ignore[arg-type]
            beneficiary_age=_optional_int(body, "beneficiaryAge"),
            decedent_age=_optional_int(body, "decedentAge"),
            target_rate=_optional_number(body, "targetRate", 0.24),
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def household_social_security_benefits_tool(body: dict[str, Any]) -> dict[str, Any]:
    """Compare a two-worker illustration with either survivor case."""
    allowed = {
        "contractVersion",
        "primaryPiaMonthly",
        "spousePiaMonthly",
        "primaryClaimAge",
        "spouseClaimAge",
        "primaryFraAge",
        "spouseFraAge",
    }
    if body.keys() - allowed:
        raise PlanningInputError("Unexpected field in benefit illustration")

    def pia(key: str) -> float:
        amount = _finite_number(_require(body, key), key)
        if not 0 <= amount <= 100_000:
            raise PlanningInputError(f"{key} must be non-negative and at most 100000")
        return amount

    def age(key: str, minimum: int) -> int:
        value = _as_int(body, key)
        if not minimum <= value <= 70:
            raise PlanningInputError(f"{key} must be between {minimum} and 70")
        return value

    primary, spouse = pia("primaryPiaMonthly"), pia("spousePiaMonthly")
    if primary == spouse == 0:
        raise PlanningInputError("at least one spouse must have a positive PIA")
    return household_social_security_benefits(
        primary_pia_monthly=primary,
        spouse_pia_monthly=spouse,
        primary_claim_age=age("primaryClaimAge", 62),
        spouse_claim_age=age("spouseClaimAge", 62),
        primary_fra_age=age("primaryFraAge", 63),
        spouse_fra_age=age("spouseFraAge", 63),
    )


def social_security_claiming_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``social_security_claiming`` — benefit by claim age + breakeven ages."""
    fra = body.get("fraAge", 67)
    if isinstance(fra, bool) or not isinstance(fra, int):
        raise PlanningInputError("fraAge must be an integer or omitted")
    try:
        return social_security_claiming(pia_monthly=_as_number(body, "piaMonthly"), fra_age=fra)
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def fire_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``fire`` — FIRE / Coast-FIRE numbers + years/age to financial independence."""
    swr = body.get("swr", 0.04)
    if isinstance(swr, bool) or not isinstance(swr, (int, float)):
        raise PlanningInputError("swr must be a number or omitted")
    try:
        return fire(
            current_age=_as_int(body, "currentAge"),
            retirement_age=_as_int(body, "retirementAge"),
            current_balance=_as_number(body, "currentBalance"),
            annual_contribution=_as_number(body, "annualContribution"),
            growth_rate=_as_number(body, "growthRate"),
            annual_spend=_as_number(body, "annualSpend"),
            swr=float(swr),
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


#: ``analyze_goals`` wire field (camelCase) → engine field (snake_case). The
#: wire contract is identity-free: NO free-text label — only an opaque ``id``,
#: the enum ``kind``, and numbers. The consumer re-attaches labels by id.
_GOAL_FIELD_MAP = {
    "id": "id",
    "kind": "kind",
    "targetAmount": "target_amount",
    "yearsToGoal": "years_to_goal",
    "currentAssets": "current_assets",
    "monthlyContribution": "monthly_contribution",
    "priority": "priority",
    "fundingYears": "funding_years",
    "inflationRate": "inflation_rate",
    "expectedReturn": "expected_return",
}

_MAX_GOALS = 100


def analyze_goals_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``analyze_goals`` — per-goal funding status + a present-value aggregate."""
    raw_goals = _require(body, "goals")
    if not isinstance(raw_goals, list) or not raw_goals:
        raise PlanningInputError("goals must be a non-empty list")
    if len(raw_goals) > _MAX_GOALS:
        raise PlanningInputError(f"at most {_MAX_GOALS} goals are supported")
    goals: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_goals):
        if not isinstance(raw, dict):
            raise PlanningInputError(f"goals[{index}] must be an object")
        kind = raw.get("kind")
        if kind is not None and (not isinstance(kind, str) or not kind):
            raise PlanningInputError(f"goals[{index}].kind must be a non-empty string")
        translated: dict[str, Any] = {}
        for wire_key, engine_key in _GOAL_FIELD_MAP.items():
            if wire_key in raw and raw[wire_key] is not None:
                translated[engine_key] = raw[wire_key]
        goals.append(translated)

    default_inflation = body.get("defaultInflationRate", 0.025)
    if isinstance(default_inflation, bool) or not isinstance(default_inflation, (int, float)):
        raise PlanningInputError("defaultInflationRate must be a number or omitted")
    default_return = body.get("defaultExpectedReturn", 0.05)
    if isinstance(default_return, bool) or not isinstance(default_return, (int, float)):
        raise PlanningInputError("defaultExpectedReturn must be a number or omitted")
    shared_pool = body.get("sharedFundingPool")
    translated_shared_pool: dict[str, Any] | None = None
    if shared_pool is not None:
        if not isinstance(shared_pool, dict):
            raise PlanningInputError("sharedFundingPool must be an object")
        translated_shared_pool = {}
        for wire_key, engine_key in (
            ("currentAssets", "current_assets"),
            ("monthlyContribution", "monthly_contribution"),
        ):
            if wire_key in shared_pool and shared_pool[wire_key] is not None:
                translated_shared_pool[engine_key] = shared_pool[wire_key]

    try:
        return analyze_goals(
            goals=goals,
            default_inflation_rate=float(default_inflation),
            default_expected_return=float(default_return),
            shared_funding_pool=translated_shared_pool,
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def _optional_number(body: dict[str, Any], key: str, default: float) -> float:
    """A numeric field that defaults when omitted; rejects non-numbers."""
    value = body.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanningInputError(f"{key} must be a number or omitted")
    return float(value)


def _optional_number_map(body: dict[str, Any], key: str) -> dict[str, float] | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise PlanningInputError(f"{key} must be an object or omitted")
    out: dict[str, float] = {}
    for item_key, item_value in value.items():
        if not isinstance(item_key, str):
            raise PlanningInputError(f"{key} keys must be strings")
        if isinstance(item_value, bool) or not isinstance(item_value, (int, float)):
            raise PlanningInputError(f"{key} values must be numbers")
        out[item_key] = float(item_value)
    return out


def _projection_tax_year(body: dict[str, Any], base_year: int | None) -> int:
    """The tax year a projection starts in: ``taxYear``, else ``baseYear``.

    A ``baseYear`` before the default table year keeps the default, because no
    older table is registered.
    """
    tax_year = _optional_int(body, "taxYear")
    if tax_year is not None:
        return tax_year
    return DEFAULT_TAX_YEAR if base_year is None else max(base_year, DEFAULT_TAX_YEAR)


def project_cash_flow_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``project_cash_flow`` — year-by-year cash flow + net worth + lifetime tax."""
    filing_status = _as_filing_status(body)
    base_year = body.get("baseYear")
    if base_year is not None and (isinstance(base_year, bool) or not isinstance(base_year, int)):
        raise PlanningInputError("baseYear must be an integer or omitted")
    tax_year = _projection_tax_year(body, base_year)
    account_balances = _optional_number_map(body, "accountBalances")
    account_returns = _optional_number_map(body, "accountReturns")
    if "currentPortfolio" in body:
        current_portfolio = _as_number(body, "currentPortfolio")
    elif account_balances is not None:
        current_portfolio = sum(account_balances.values())
    else:
        current_portfolio = _as_number(body, "currentPortfolio")
    expense_inflation_rate = _optional_number(body, "expenseInflationRate", 0.025)
    healthcare_inflation_rate = _optional_number(
        body, "healthcareInflationRate", expense_inflation_rate
    )
    ltc_shock = _parse_ltc_shock(body, default_cost_inflation=healthcare_inflation_rate)
    try:
        return project_cash_flow(
            current_age=_as_int(body, "currentAge"),
            retirement_age=_as_int(body, "retirementAge"),
            terminal_age=_as_int(body, "terminalAge"),
            current_income=_as_number(body, "currentIncome"),
            current_expenses=_as_number(body, "currentExpenses"),
            current_portfolio=current_portfolio,
            filing_status=filing_status,
            income_growth_rate=_optional_number(body, "incomeGrowthRate", 0.03),
            expense_inflation_rate=expense_inflation_rate,
            expected_return=_optional_number(body, "expectedReturn", 0.05),
            retirement_income=_optional_number(body, "retirementIncome", 0.0),
            income_streams=_parse_income_streams(body),
            current_liabilities=_optional_number(body, "currentLiabilities", 0.0),
            base_year=base_year,
            tax_year=tax_year,
            account_balances=account_balances,
            account_returns=account_returns,
            early_withdrawal_penalty_age=_optional_number(body, "earlyWithdrawalPenaltyAge", 59.5),
            early_withdrawal_penalty_rate=_optional_number(
                body, "earlyWithdrawalPenaltyRate", 0.10
            ),
            ltc_shock=ltc_shock,
            birth_year=_optional_int(body, "birthYear"),
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def _parse_social_security_income(
    body: dict[str, Any], key: str = "socialSecurity"
) -> SocialSecurityIncome | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise PlanningInputError(f"{key} must be an object or omitted")
    allowed = {"piaMonthly", "claimAge", "fraAge", "colaRate"}
    extra = set(value) - allowed
    if extra:
        raise PlanningInputError(
            f"{key} only accepts {', '.join(sorted(allowed))}; got {sorted(extra)}"
        )
    try:
        fra_age = _optional_int(value, "fraAge")
        return SocialSecurityIncome(
            pia_monthly=_as_number(value, "piaMonthly"),
            claim_age=_as_int(value, "claimAge"),
            fra_age=67 if fra_age is None else fra_age,
            cola_rate=_optional_number(value, "colaRate", 0.0),
        )
    except PlanningInputError:
        raise
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def _parse_income_streams(body: dict[str, Any]) -> tuple[IncomeStream, ...]:
    value = body.get("incomeStreams", [])
    if value is None:
        return ()
    if not isinstance(value, list):
        raise PlanningInputError("incomeStreams must be a list or omitted")
    allowed = {"kind", "annualAmount", "startAge", "endAge", "colaRate", "taxablePortionPct"}
    streams: list[IncomeStream] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise PlanningInputError(f"incomeStreams[{index}] must be an object")
        extra = set(item) - allowed
        if extra:
            raise PlanningInputError(
                f"incomeStreams[{index}] only accepts {', '.join(sorted(allowed))}; "
                f"got {sorted(extra)}"
            )
        kind = _as_str(item, "kind")
        if kind not in {"pension", "annuity"}:
            raise PlanningInputError(f"incomeStreams[{index}].kind must be pension or annuity")
        streams.append(
            IncomeStream(
                kind=cast(Any, kind),
                annual_amount=_as_number(item, "annualAmount"),
                start_age=_as_int(item, "startAge"),
                end_age=_optional_int(item, "endAge"),
                taxable_portion_pct=_optional_number(item, "taxablePortionPct", 100.0),
                cola_rate=_optional_number(item, "colaRate", 0.0),
            )
        )
    return tuple(streams)


def income_layering_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``income_layering`` — year-by-year stacked retirement income timeline."""
    allowed = {
        "contractVersion",
        "currentAge",
        "terminalAge",
        "spendingTarget",
        "retirementAge",
        "earnedIncome",
        "wageGrowthRate",
        "spendingInflationRate",
        "filingStatus",
        "taxYear",
        "baseYear",
        "socialSecurity",
        "incomeStreams",
        "accountBalances",
        "accountReturns",
        "expectedReturn",
        "bracketFillTargetRate",
        "birthYear",
        "state",
        "residencyChange",
        "spouseSocialSecurity",
        "survivorYear",
        "survivorFilingStatus",
    }
    extra = set(body) - allowed
    if extra:
        raise PlanningInputError(
            f"income_layering only accepts {', '.join(sorted(allowed))}; got {sorted(extra)}"
        )
    filing_status = _as_filing_status(body)
    base_year = body.get("baseYear")
    if base_year is not None and (isinstance(base_year, bool) or not isinstance(base_year, int)):
        raise PlanningInputError("baseYear must be an integer or omitted")
    tax_year = _projection_tax_year(body, base_year)
    retirement_age = _optional_int(body, "retirementAge")
    bracket_fill = body.get("bracketFillTargetRate")
    if bracket_fill is not None and (
        isinstance(bracket_fill, bool) or not isinstance(bracket_fill, (int, float))
    ):
        raise PlanningInputError("bracketFillTargetRate must be a number or omitted")
    survivor_filing = body.get("survivorFilingStatus", "single")
    if not isinstance(survivor_filing, str):
        raise PlanningInputError("survivorFilingStatus must be a string or omitted")
    try:
        return income_layering(
            current_age=_as_int(body, "currentAge"),
            terminal_age=_as_int(body, "terminalAge"),
            spending_target=_as_number(body, "spendingTarget"),
            retirement_age=retirement_age,
            earned_income=_optional_number(body, "earnedIncome", 0.0),
            wage_growth_rate=_optional_number(body, "wageGrowthRate", 0.03),
            spending_inflation_rate=_optional_number(body, "spendingInflationRate", 0.025),
            filing_status=filing_status,
            tax_year=tax_year,
            base_year=base_year,
            social_security=_parse_social_security_income(body),
            spouse_social_security=_parse_social_security_income(body, "spouseSocialSecurity"),
            income_streams=_parse_income_streams(body),
            account_balances=_optional_number_map(body, "accountBalances"),
            account_returns=_optional_number_map(body, "accountReturns"),
            expected_return=_optional_number(body, "expectedReturn", 0.05),
            bracket_fill_target_rate=float(bracket_fill) if bracket_fill is not None else None,
            birth_year=_optional_int(body, "birthYear"),
            state=_optional_state_code(body, "state"),
            residency_change=_optional_residency_change(body),
            survivor_year=_optional_int(body, "survivorYear"),
            survivor_filing_status=cast(Any, survivor_filing),
        )
    except InfeasiblePlanError as exc:
        raise PlanningInfeasibleError(str(exc)) from exc
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def cashflow_planning_bridge_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``cashflow_planning_bridge`` — derived monthly close into planning inputs."""
    volatility = body.get("spendingVolatility", "medium")
    if not isinstance(volatility, str):
        raise PlanningInputError("spendingVolatility must be a string or omitted")
    try:
        return cashflow_planning_bridge(
            months_analyzed=_as_int(body, "monthsAnalyzed"),
            average_monthly_spending=_as_number(body, "averageMonthlySpending"),
            essential_monthly_spending=_as_number(body, "essentialMonthlySpending"),
            lifestyle_monthly_spending=_as_number(body, "lifestyleMonthlySpending"),
            average_monthly_income=_as_number(body, "averageMonthlyIncome"),
            average_monthly_savings=_as_number(body, "averageMonthlySavings"),
            current_cash_reserve=_as_number(body, "currentCashReserve"),
            target_cash_reserve_months=_as_number(body, "targetCashReserveMonths"),
            one_time_expense_adjustment=_optional_number(body, "oneTimeExpenseAdjustment", 0.0),
            spending_volatility=cast(Any, volatility),
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


class _HouseholdAlmRequest(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", allow_inf_nan=False)

    liquid_reserves: Decimal = Field(ge=0)
    monthly_fixed_obligations: Decimal = Field(ge=0)
    monthly_primary_earned_income: Decimal = Field(ge=0)
    monthly_other_earned_income: Decimal = Field(ge=0)
    monthly_passive_income: Decimal = Field(ge=0)
    monthly_flexible_spending: Decimal = Field(ge=0)
    shock_fraction: Decimal = Field(ge=0, le=1)


def household_alm_snapshot_tool(body: dict[str, Any]) -> dict[str, Any]:
    """Compute reserve runway and income shocks from stated household amounts."""
    try:
        request = _HouseholdAlmRequest.model_validate(body)
        return household_alm_snapshot(**request.model_dump())
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        raise PlanningInputError(f"{error['loc'][0]}: {error['msg']}") from exc
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc
    except DecimalException as exc:
        raise PlanningInputError("amounts exceed supported decimal precision") from exc


def cash_reserve_analysis_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``cash_reserve_analysis`` — reserve coverage against essential spending."""
    secondary = body.get("secondaryTargetMonths")
    if secondary is not None and (
        isinstance(secondary, bool) or not isinstance(secondary, (int, float))
    ):
        raise PlanningInputError("secondaryTargetMonths must be a number or omitted")
    try:
        return cash_reserve_analysis(
            monthly_essential_spending=_as_number(body, "monthlyEssentialSpending"),
            monthly_total_spending=_as_number(body, "monthlyTotalSpending"),
            current_cash_reserve=_as_number(body, "currentCashReserve"),
            target_months=_as_number(body, "targetMonths"),
            secondary_target_months=float(secondary) if secondary is not None else None,
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def budget_pacing_projection_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``budget_pacing_projection`` — month-end budget pace from aggregate spend."""
    try:
        return budget_pacing_projection(
            month_day=_as_int(body, "monthDay"),
            days_in_month=_as_int(body, "daysInMonth"),
            month_to_date_spending=_as_number(body, "monthToDateSpending"),
            monthly_budget=_as_number(body, "monthlyBudget"),
            recurring_remaining=_optional_number(body, "recurringRemaining", 0.0),
            known_one_time_remaining=_optional_number(body, "knownOneTimeRemaining", 0.0),
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def risk_metrics_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``risk_metrics`` — annualized risk statistics for a periodic return series."""
    rf = body.get("riskFreeRate", 0.0)
    if isinstance(rf, bool) or not isinstance(rf, (int, float)):
        raise PlanningInputError("riskFreeRate must be a number or omitted")
    ppy = body.get("periodsPerYear", 1)
    if isinstance(ppy, bool) or not isinstance(ppy, int):
        raise PlanningInputError("periodsPerYear must be an integer or omitted")
    try:
        return risk_metrics(
            returns=_as_num_list(body, "returns"),
            risk_free_rate=float(rf),
            periods_per_year=ppy,
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def risk_profile_score_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``risk_profile_score`` — fixed-question risk profile scoring."""

    allowed = {"contractVersion", "answers"}
    extra = set(body) - allowed
    if extra:
        raise PlanningInputError(
            f"risk_profile_score only accepts {sorted(allowed)}; got {sorted(extra)}"
        )
    raw_answers = _require(body, "answers")
    if not isinstance(raw_answers, dict):
        raise PlanningInputError("answers must be an object of question id to answer id")
    answers: dict[str, str] = {}
    for key, value in raw_answers.items():
        if not isinstance(key, str):
            raise PlanningInputError("answers keys must be strings")
        if not isinstance(value, str):
            raise PlanningInputError(f"answers.{key} must be a string answer id")
        answers[key] = value
    try:
        return risk_profile_score(answers)
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def _parse_twr_periods(body: dict[str, Any]) -> list[TwrPeriod] | None:
    raw = body.get("twrPeriods")
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        raise PlanningInputError("twrPeriods must be a non-empty array when supplied")
    allowed = {"startValue", "endValue", "netExternalFlow"}
    periods: list[TwrPeriod] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise PlanningInputError(f"twrPeriods[{index}] must be an object")
        extra = set(item) - allowed
        if extra:
            raise PlanningInputError(
                f"twrPeriods[{index}] only accepts {sorted(allowed)}; got {sorted(extra)}"
            )
        start = _finite_number(item.get("startValue"), f"twrPeriods[{index}].startValue")
        end = _finite_number(item.get("endValue"), f"twrPeriods[{index}].endValue")
        flow = _finite_number(
            item.get("netExternalFlow", 0.0), f"twrPeriods[{index}].netExternalFlow"
        )
        periods.append(
            TwrPeriod(
                start_value=start,
                end_value=end,
                net_external_flow=flow,
            )
        )
    return periods


def _parse_mwr_flows(body: dict[str, Any]) -> list[MwrCashFlow] | None:
    raw = body.get("mwrFlows")
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        raise PlanningInputError("mwrFlows must be a non-empty array when supplied")
    allowed = {"tYears", "amount"}
    flows: list[MwrCashFlow] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise PlanningInputError(f"mwrFlows[{index}] must be an object")
        extra = set(item) - allowed
        if extra:
            raise PlanningInputError(
                f"mwrFlows[{index}] only accepts {sorted(allowed)}; got {sorted(extra)}"
            )
        t_years = _finite_number(item.get("tYears"), f"mwrFlows[{index}].tYears")
        amount = _finite_number(item.get("amount"), f"mwrFlows[{index}].amount")
        flows.append(MwrCashFlow(t_years=t_years, amount=amount))
    return flows


def performance_analysis_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``performance_analysis`` — TWR/MWR/fee-drag/benchmark return math."""

    allowed = {
        "contractVersion",
        "twrPeriods",
        "flowTiming",
        "periodsPerYear",
        "mwrFlows",
        "terminalValue",
        "terminalTimeYears",
        "grossReturns",
        "feeRates",
        "portfolioReturns",
        "benchmarkReturns",
    }
    extra = set(body) - allowed
    if extra:
        raise PlanningInputError(
            f"performance_analysis only accepts {', '.join(sorted(allowed))}; got {sorted(extra)}"
        )
    flow_timing = body.get("flowTiming", "start")
    if not isinstance(flow_timing, str):
        raise PlanningInputError("flowTiming must be start, end, or omitted")
    periods_per_year = body.get("periodsPerYear", 1)
    if (
        isinstance(periods_per_year, bool)
        or not isinstance(periods_per_year, int)
        or periods_per_year < 1
    ):
        raise PlanningInputError("periodsPerYear must be a positive integer or omitted")
    terminal_value = (
        _finite_number(body["terminalValue"], "terminalValue") if "terminalValue" in body else None
    )
    terminal_time = (
        _finite_number(body["terminalTimeYears"], "terminalTimeYears")
        if "terminalTimeYears" in body
        else None
    )

    try:
        return performance_analysis(
            twr_periods=_parse_twr_periods(body),
            flow_timing=cast(Any, flow_timing),
            periods_per_year=periods_per_year,
            mwr_flows=_parse_mwr_flows(body),
            terminal_value=terminal_value,
            terminal_time_years=terminal_time,
            gross_returns=(
                _as_finite_num_list(body, "grossReturns") if "grossReturns" in body else None
            ),
            fee_rates=_as_finite_num_list(body, "feeRates") if "feeRates" in body else None,
            portfolio_returns=(
                _as_finite_num_list(body, "portfolioReturns")
                if "portfolioReturns" in body
                else None
            ),
            benchmark_returns=(
                _as_finite_num_list(body, "benchmarkReturns")
                if "benchmarkReturns" in body
                else None
            ),
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def rebalance_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``rebalance`` — drift + self-financing trades to reach target weights.

    Current holdings come from the same blended portfolio as the other
    portfolio tools (accounts × allocations); ``targetWeights`` is the desired
    allocation (ids must be declared asset classes, weights sum to 1).
    """
    asset_classes = _validate_asset_classes(body, require_lambda=False)
    asset_ids = [str(a["id"]) for a in asset_classes]
    if len(set(asset_ids)) != len(asset_ids):
        raise PlanningInputError("asset class ids must be unique")
    weights, total = _blended_weights(body.get("accounts"), asset_ids)
    holdings = {aid: w * total for aid, w in zip(asset_ids, weights, strict=True)}

    raw_targets = _require(body, "targetWeights")
    if not isinstance(raw_targets, dict) or not raw_targets:
        raise PlanningInputError("targetWeights must be a non-empty object")
    id_set = set(asset_ids)
    targets: dict[str, float] = {}
    for asset_id, weight in raw_targets.items():
        if asset_id not in id_set:
            raise PlanningInputError(
                f"targetWeights references undeclared asset class '{asset_id}'"
            )
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise PlanningInputError("target weights must be numbers")
        targets[asset_id] = float(weight)
    try:
        return rebalance(holdings=holdings, target_weights=targets)
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def _regime_conditioned_swr_tool(
    body: dict[str, Any], regime_engine: RegimeEngine
) -> dict[str, Any]:
    """``regime_conditioned_swr`` — base SWR adjusted for the LIVE macro regime."""
    base = body.get("baseSwr", 0.04)
    if isinstance(base, bool) or not isinstance(base, (int, float)):
        raise PlanningInputError("baseSwr must be a number or omitted")
    balance = body.get("portfolioBalance")
    if balance is not None and (isinstance(balance, bool) or not isinstance(balance, (int, float))):
        raise PlanningInputError("portfolioBalance must be a number or omitted")
    regime = to_generic_regime(regime_engine.classify().regime)
    try:
        return regime_conditioned_swr(
            regime=regime,
            base_swr=float(base),
            portfolio_balance=float(balance) if balance is not None else None,
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def _portfolio_xray_tool(body: dict[str, Any], regime_engine: RegimeEngine) -> dict[str, Any]:
    """``portfolio_xray`` — regime-aware structural diagnostics for a portfolio."""
    asset_classes = _validate_asset_classes(body, require_lambda=False)
    asset_ids = [str(a["id"]) for a in asset_classes]
    if len(set(asset_ids)) != len(asset_ids):
        raise PlanningInputError("asset class ids must be unique")
    means = [_num_field(a, "expectedReturn") for a in asset_classes]
    vols = [_num_field(a, "volatility") for a in asset_classes]
    lambdas = [
        float(a["lambda"]) if isinstance(a.get("lambda"), (int, float)) else 0.0
        for a in asset_classes
    ]
    weights, _total = _blended_weights(body.get("accounts"), asset_ids)
    accounts = body["accounts"]  # validated by _blended_weights above
    balances: dict[str, float] = {}
    for acct in accounts:
        balances[acct["type"]] = balances.get(acct["type"], 0.0) + float(acct["balance"])
    regime = to_generic_regime(regime_engine.classify().regime)
    try:
        return portfolio_xray(
            asset_ids=asset_ids,
            weights=weights,
            means=means,
            vols=vols,
            lambdas=lambdas,
            account_balances=balances,
            regime=regime,
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def _correlation_matrix_tool(body: dict[str, Any], market: MarketDataProvider) -> dict[str, Any]:
    """``correlation_matrix`` — real-data return correlation across asset classes."""
    ids = _as_str_list(body, "assetClassIds")
    lookback = body.get("lookbackDays", _DEFAULT_LOOKBACK_DAYS)
    if (
        isinstance(lookback, bool)
        or not isinstance(lookback, int)
        or not _MIN_LOOKBACK_DAYS <= lookback <= _MAX_LOOKBACK_DAYS
    ):
        raise PlanningInputError(
            f"lookbackDays must be an integer in [{_MIN_LOOKBACK_DAYS}, {_MAX_LOOKBACK_DAYS}]"
        )
    shrinkage = body.get("shrinkage", True)
    if not isinstance(shrinkage, bool):
        raise PlanningInputError("shrinkage must be a boolean")

    proxies = proxy_tickers()
    tickers: dict[str, str] = {}
    for asset_id in ids:
        ticker = proxies.get(asset_id)
        if ticker is None:
            raise PlanningInfeasibleError(
                f"no return series available for asset class '{asset_id}'. "
                f"Supported asset classes: {', '.join(sorted(proxies))}."
            )
        tickers[asset_id] = ticker

    returns_by_id, as_of = _fetch_aligned_returns(market, tickers, lookback=lookback)
    matrix = correlation_matrix(returns_by_id, shrinkage=shrinkage)
    return {"matrix": matrix, "asOf": as_of}


def _capital_market_assumptions_tool(
    body: dict[str, Any], market: MarketDataProvider
) -> dict[str, Any]:
    """``capital_market_assumptions`` — the engine's real-data asset assumptions.

    Returns ``assetClasses`` (forward expectedReturn + lambda from the engine's
    house view; volatility from the proxy's real history) and a real ``correlations``
    matrix + an ``asOf`` date. Shapes are drop-in for a ``monte_carlo_decumulation``
    request. Unknown id → 400; omitted ids → the full default universe.
    """
    raw_ids = body.get("assetClassIds")
    if raw_ids is None or raw_ids == []:
        ids = universe_ids()
    elif isinstance(raw_ids, list) and all(isinstance(x, str) for x in raw_ids):
        ids = raw_ids
    else:
        raise PlanningInputError("assetClassIds must be a list of strings (or omitted)")

    unknown = [i for i in ids if i not in ASSET_UNIVERSE]
    if unknown:
        raise PlanningInputError(
            f"unknown asset class id(s): {', '.join(unknown)}. "
            f"Known asset classes: {', '.join(universe_ids())}."
        )

    as_of = body.get("asOf")
    if as_of is not None and not isinstance(as_of, str):
        raise PlanningInputError("asOf must be an ISO date string (or omitted)")

    tickers = {i: ASSET_UNIVERSE[i].ticker for i in ids}
    returns_by_id, resolved_as_of = _fetch_aligned_returns(
        market, tickers, lookback=_DEFAULT_LOOKBACK_DAYS, as_of=as_of
    )

    asset_classes: list[dict[str, Any]] = []
    for asset_id in ids:
        assumption = ASSET_UNIVERSE[asset_id]
        returns = returns_by_id[asset_id]
        volatility = (
            statistics.pstdev(returns) * math.sqrt(_TRADING_DAYS) if len(returns) > 1 else 0.0
        )
        asset_classes.append(
            {
                "id": asset_id,
                "label": assumption.label,
                "expectedReturn": assumption.expected_return,
                "volatility": round(volatility, 4),
                "lambda": assumption.lambda_,
            }
        )

    correlations = correlation_matrix(returns_by_id, shrinkage=True)
    return {"assetClasses": asset_classes, "correlations": correlations, "asOf": resolved_as_of}


def _historical_blend_tool(body: dict[str, Any], market: MarketDataProvider) -> dict[str, Any]:
    """``historical_blend`` — monthly historical index-blend exhibit."""

    allowed = {
        "contractVersion",
        "assetClassIds",
        "weights",
        "lookbackDays",
        "asOf",
        "rebalanceFrequency",
        "initialValue",
    }
    extra = set(body) - allowed
    if extra:
        raise PlanningInputError(
            f"historical_blend only accepts {', '.join(sorted(allowed))}; got {sorted(extra)}"
        )

    raw_weights = _require(body, "weights")
    if not isinstance(raw_weights, dict) or not raw_weights:
        raise PlanningInputError("weights must be a non-empty object keyed by asset class id")

    raw_ids = body.get("assetClassIds")
    if raw_ids is None or raw_ids == []:
        ids = list(raw_weights)
    elif isinstance(raw_ids, list) and all(isinstance(x, str) for x in raw_ids):
        ids = raw_ids
    else:
        raise PlanningInputError("assetClassIds must be a list of strings (or omitted)")
    if len(set(ids)) != len(ids):
        raise PlanningInputError("assetClassIds must be unique")
    if len(ids) > _MAX_ASSET_CLASSES:
        raise PlanningInputError(f"at most {_MAX_ASSET_CLASSES} asset classes are supported")

    unknown = [i for i in ids if i not in ASSET_UNIVERSE]
    if unknown:
        raise PlanningInputError(
            f"unknown asset class id(s): {', '.join(unknown)}. "
            f"Known asset classes: {', '.join(universe_ids())}."
        )
    if set(raw_weights) != set(ids):
        raise PlanningInputError("weights must contain exactly the selected assetClassIds")

    weights: dict[str, float] = {}
    for asset_id in ids:
        value = raw_weights[asset_id]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PlanningInputError("weights values must be numbers")
        weights[asset_id] = float(value)

    lookback = body.get("lookbackDays", _HISTORICAL_BLEND_LOOKBACK_DAYS)
    if (
        isinstance(lookback, bool)
        or not isinstance(lookback, int)
        or not _MIN_LOOKBACK_DAYS <= lookback <= _MAX_LOOKBACK_DAYS
    ):
        raise PlanningInputError(
            f"lookbackDays must be an integer in [{_MIN_LOOKBACK_DAYS}, {_MAX_LOOKBACK_DAYS}]"
        )
    as_of = body.get("asOf")
    if as_of is not None and not isinstance(as_of, str):
        raise PlanningInputError("asOf must be an ISO date string (or omitted)")
    if isinstance(as_of, str):
        as_of = _validate_iso_date(as_of, "asOf")
    rebalance_frequency = body.get("rebalanceFrequency", "monthly")
    if not isinstance(rebalance_frequency, str):
        raise PlanningInputError("rebalanceFrequency must be monthly, annual, none, or omitted")
    initial_value = body.get("initialValue", 1.0)
    if isinstance(initial_value, bool) or not isinstance(initial_value, (int, float)):
        raise PlanningInputError("initialValue must be a number or omitted")

    tickers = {i: ASSET_UNIVERSE[i].ticker for i in ids}
    returns_by_id, months, resolved_as_of = _fetch_aligned_monthly_returns(
        market, tickers, lookback=lookback, as_of=as_of
    )
    try:
        payload = historical_blend(
            monthly_returns_by_id=returns_by_id,
            weights=weights,
            month_labels=months,
            rebalance_frequency=rebalance_frequency,
            initial_value=float(initial_value),
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc
    payload["asOf"] = resolved_as_of
    payload["assetClasses"] = [
        {
            "id": asset_id,
            "label": ASSET_UNIVERSE[asset_id].label,
            "weight": round(weights[asset_id], 6),
        }
        for asset_id in ids
    ]
    return payload


#: ``riskProfile`` → mean-variance risk-aversion (lambda) for max_quadratic_utility.
#: Higher lambda penalizes variance more (conservative, bond-tilted); lower
#: tolerates it (aggressive, return-tilted). Monotonic across the efficient frontier.
RISK_AVERSION_BY_PROFILE: dict[str, float] = {
    "conservative": 8.0,
    "moderate_conservative": 5.0,
    "moderate": 3.0,
    "moderate_aggressive": 1.75,
    "aggressive": 1.0,
}

#: Objectives the moments-driven allocator accepts (mirrors MOMENT_OBJECTIVES;
#: kept local so importing tools.py never imports the optimization package).
_ALLOCATION_OBJECTIVES = frozenset(
    {"max_sharpe", "min_volatility", "max_quadratic_utility", "efficient_return", "efficient_risk"}
)


def _resolve_allocation_universe(body: dict[str, Any]) -> list[str]:
    """Validate ``assetClassIds`` (default = full universe) for the allocator."""
    raw_ids = body.get("assetClassIds")
    if raw_ids is None or raw_ids == []:
        ids = universe_ids()
    elif isinstance(raw_ids, list) and all(isinstance(x, str) for x in raw_ids):
        ids = raw_ids
    else:
        raise PlanningInputError("assetClassIds must be a list of strings (or omitted)")
    if len(set(ids)) != len(ids):
        raise PlanningInputError("assetClassIds must be unique")
    unknown = [i for i in ids if i not in ASSET_UNIVERSE]
    if unknown:
        raise PlanningInputError(
            f"unknown asset class id(s): {', '.join(unknown)}. "
            f"Known asset classes: {', '.join(universe_ids())}."
        )
    if len(ids) < 2:
        raise PlanningInputError("optimize_allocation needs at least 2 asset classes")
    if len(ids) > _MAX_ASSET_CLASSES:
        raise PlanningInputError(f"at most {_MAX_ASSET_CLASSES} asset classes are supported")
    return ids


def _resolve_weight_bounds(body: dict[str, Any], n_assets: int) -> tuple[float, float]:
    """Validate optional ``weightBounds`` ([min, max]); default (0, 1)."""
    raw = body.get("weightBounds")
    if raw is None:
        return (0.0, 1.0)
    if (
        not isinstance(raw, list)
        or len(raw) != 2
        or any(isinstance(b, bool) or not isinstance(b, (int, float)) for b in raw)
    ):
        raise PlanningInputError("weightBounds must be a [min, max] pair of numbers")
    lo, hi = float(raw[0]), float(raw[1])
    if not 0.0 <= lo <= hi <= 1.0:
        raise PlanningInputError("weightBounds must satisfy 0 <= min <= max <= 1")
    if hi * n_assets < 1.0:
        raise PlanningInfeasibleError(
            f"weightBounds upper bound {hi} is too low for {n_assets} assets "
            f"(a fully-invested portfolio needs an upper bound >= {1.0 / n_assets:.3f})"
        )
    if lo * n_assets > 1.0:
        raise PlanningInfeasibleError(
            f"weightBounds lower bound {lo} is too high for {n_assets} assets "
            f"(the minimum weights already exceed 100%; need a lower bound <= {1.0 / n_assets:.3f})"
        )
    return (lo, hi)


def _resolve_allocation_objective(
    body: dict[str, Any], live_regime: str, regime_optimizer_map: dict[str, str]
) -> tuple[str, str, float, float | None, float | None]:
    """Resolve (objective, source, riskAversion, targetReturn, targetVolatility).

    Precedence: explicit ``objective`` > ``riskProfile`` > (``regimeAware`` ⇒
    regime-selected) > ``max_sharpe``. ``riskProfile`` maps to
    ``max_quadratic_utility`` at the profile's risk-aversion.
    """
    objective = body.get("objective")
    risk_profile = body.get("riskProfile")
    risk_aversion = 1.0
    target_return: float | None = None
    target_volatility: float | None = None

    if objective is not None:
        if risk_profile is not None:
            raise PlanningInputError("pass either objective or riskProfile, not both")
        if not isinstance(objective, str) or objective not in _ALLOCATION_OBJECTIVES:
            raise PlanningInputError(f"objective must be one of {sorted(_ALLOCATION_OBJECTIVES)}")
        if objective == "max_quadratic_utility":
            ra = body.get("riskAversion", 3.0)
            if isinstance(ra, bool) or not isinstance(ra, (int, float)) or ra <= 0:
                raise PlanningInputError("riskAversion must be a positive number")
            risk_aversion = float(ra)
        elif objective == "efficient_return":
            target_return = _as_number(body, "targetReturn")
        elif objective == "efficient_risk":
            target_volatility = _as_number(body, "targetVolatility")
        return objective, "explicit", risk_aversion, target_return, target_volatility

    if risk_profile is not None:
        if not isinstance(risk_profile, str) or risk_profile not in RISK_AVERSION_BY_PROFILE:
            raise PlanningInputError(
                f"riskProfile must be one of {sorted(RISK_AVERSION_BY_PROFILE)}"
            )
        return (
            "max_quadratic_utility",
            "riskProfile",
            RISK_AVERSION_BY_PROFILE[risk_profile],
            None,
            None,
        )

    regime_aware = body.get("regimeAware", True)
    if not isinstance(regime_aware, bool):
        raise PlanningInputError("regimeAware must be a boolean")
    if regime_aware:
        selected = regime_optimizer_map.get(live_regime, "max_sharpe")
        # The regime map may select 'hrp' (TRANSITION); HRP has no moments-only
        # form, so fall back to its risk-robust intent: min_volatility.
        if selected not in _ALLOCATION_OBJECTIVES:
            selected = "min_volatility"
        return selected, "regime", risk_aversion, None, None
    return "max_sharpe", "default", risk_aversion, None, None


def _finite_round(value: float | None, ndigits: int) -> float | None:
    """Round a metric; coerce ``None`` and non-finite (inf/nan) to ``None``.

    A degenerate input (e.g. a zero-volatility asset) can drive Sharpe to ±inf.
    ``inf``/``nan`` are not JSON-compliant and would crash the response renderer
    outside the gateway's error mapping, so normalize them to ``null`` here.
    """
    if value is None or not math.isfinite(value):
        return None
    return round(value, ndigits)


def _optimize_allocation_tool(
    body: dict[str, Any], market: MarketDataProvider, regime_engine: RegimeEngine
) -> dict[str, Any]:
    """``optimize_allocation`` — optimizer-driven target asset-class weights.

    Composes the engine's capital-market assumptions — forward house-view returns
    (or a ``historical`` mean), real-data volatility, and a Ledoit-Wolf-shrunk
    correlation matrix — into a mean-variance optimization, returning target
    weights per asset class. Driven by a ``riskProfile`` (mapped to a
    mean-variance risk-aversion), an explicit ``objective``, or — by default — an
    objective selected for the LIVE macro regime. Educational illustration only,
    not investment advice or a recommendation.
    """
    from ...engine.optimization import REGIME_OPTIMIZER_MAP, optimize_from_moments

    ids = _resolve_allocation_universe(body)

    return_model = body.get("returnModel", "house_view")
    if return_model not in ("house_view", "historical"):
        raise PlanningInputError("returnModel must be 'house_view' or 'historical'")

    lookback = body.get("lookbackDays", _DEFAULT_LOOKBACK_DAYS)
    if (
        isinstance(lookback, bool)
        or not isinstance(lookback, int)
        or not _MIN_LOOKBACK_DAYS <= lookback <= _MAX_LOOKBACK_DAYS
    ):
        raise PlanningInputError(
            f"lookbackDays must be an integer in [{_MIN_LOOKBACK_DAYS}, {_MAX_LOOKBACK_DAYS}]"
        )

    as_of = body.get("asOf")
    if as_of is not None and not isinstance(as_of, str):
        raise PlanningInputError("asOf must be an ISO date string (or omitted)")

    rf = body.get("riskFreeRate", 0.045)
    if isinstance(rf, bool) or not isinstance(rf, (int, float)):
        raise PlanningInputError("riskFreeRate must be a number or omitted")
    rf = float(rf)

    weight_bounds = _resolve_weight_bounds(body, len(ids))

    raw_regime = regime_engine.classify().regime
    live_regime = str(getattr(raw_regime, "value", raw_regime))
    objective, objective_source, risk_aversion, target_return, target_volatility = (
        _resolve_allocation_objective(body, live_regime, dict(REGIME_OPTIMIZER_MAP))
    )

    tickers = {i: ASSET_UNIVERSE[i].ticker for i in ids}
    returns_by_id, resolved_as_of = _fetch_aligned_returns(
        market, tickers, lookback=lookback, as_of=as_of
    )

    vol_by_id: dict[str, float] = {}
    for asset_id in ids:
        series = returns_by_id[asset_id]
        vol_by_id[asset_id] = (
            statistics.pstdev(series) * math.sqrt(_TRADING_DAYS) if len(series) > 1 else 0.0
        )
    # A zero-variance asset can't be risk-optimized: its correlation row is 0/0
    # (NaN) and it would make the covariance singular. Reject it cleanly (422)
    # rather than letting NaN propagate into the solver.
    degenerate = [aid for aid in ids if vol_by_id[aid] <= 0.0]
    if degenerate:
        raise PlanningInfeasibleError(
            "cannot optimize: no price variation (zero estimated volatility) for "
            f"asset class(es): {', '.join(degenerate)}"
        )
    corr = correlation_matrix(returns_by_id, shrinkage=True)
    # Annualized covariance from the published CMA: Sigma_ij = corr_ij * vol_i * vol_j.
    cov = [[corr[ri][ci] * vol_by_id[ri] * vol_by_id[ci] for ci in ids] for ri in ids]

    if return_model == "house_view":
        mu = {i: ASSET_UNIVERSE[i].expected_return for i in ids}
    else:
        # Historical: the mean of daily LOG returns annualizes to a *geometric*
        # (continuously-compounded) drift, but mean-variance optimization expects
        # the *arithmetic* expected return. They differ by ~sigma^2/2, so add the
        # convexity adjustment (vol_by_id is already the annualized stdev, so its
        # square is the annualized variance). Without this, the historical model
        # double-penalizes high-volatility assets.
        mu = {
            i: statistics.fmean(returns_by_id[i]) * _TRADING_DAYS + 0.5 * vol_by_id[i] ** 2
            for i in ids
        }

    try:
        result = optimize_from_moments(
            mu,
            cov,
            ids,
            objective=objective,
            risk_aversion=risk_aversion,
            target_return=target_return,
            target_volatility=target_volatility,
            weight_bounds=weight_bounds,
            risk_free_rate=rf,
        )
    except ImportError as exc:
        raise PlanningInfeasibleError(
            "portfolio optimization requires the optional PyPortfolioOpt dependency "
            "(the [optimization] extra), which this deployment does not have installed."
        ) from exc
    except ValueError as exc:
        raise PlanningInfeasibleError(f"could not solve the allocation: {exc}") from exc

    weights = {aid: round(w, 6) for aid, w in result.weights.items() if abs(w) > 1e-6}
    asset_classes = [
        {
            "id": aid,
            "label": ASSET_UNIVERSE[aid].label,
            "expectedReturn": round(mu[aid], 6),
            "volatility": round(vol_by_id[aid], 6),
            "weight": round(result.weights.get(aid, 0.0), 6),
        }
        for aid in ids
    ]
    payload: dict[str, Any] = {
        "weights": weights,
        "assetClasses": asset_classes,
        "objective": result.method,
        "objectiveSource": objective_source,
        "returnModel": return_model,
        "expectedReturn": _finite_round(result.expected_return, 6),
        "expectedVolatility": _finite_round(result.expected_volatility, 6),
        "sharpeRatio": _finite_round(result.sharpe_ratio, 4),
        "riskFreeRate": rf,
        "weightBounds": list(weight_bounds),
        "regime": live_regime,
        "asOf": resolved_as_of,
    }
    risk_profile = body.get("riskProfile")
    if isinstance(risk_profile, str):
        payload["riskProfile"] = risk_profile
    if objective == "max_quadratic_utility":
        payload["riskAversion"] = risk_aversion
    if objective_source == "regime":
        payload["regimeNote"] = f"Objective '{result.method}' selected for the live regime."
    return payload


_MAX_REPORT_SECTIONS = 40
_REPORT_PRESETS = frozenset(("custom", "wealth_roadmap"))
_REPORT_SCOPES = frozenset(("focused", "full"))


def _parse_report_metadata(body: dict[str, Any], scope: str) -> dict[str, Any]:
    raw = body.get("metadata", {})
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise PlanningInputError("metadata must be an object or omitted")
    allowed = {"assumptionVersion", "cmaVersion", "taxYear", "seed", "engineReference"}
    extra = set(raw) - allowed
    if extra:
        raise PlanningInputError(
            f"metadata only accepts {', '.join(sorted(allowed))}; got {sorted(extra)}"
        )

    def optional_str(key: str, default: str | None = None, *, required: bool = False) -> str | None:
        value = raw.get(key, default)
        if value is None:
            if required:
                raise PlanningInputError(f"metadata.{key} is required for wealth_roadmap")
            return None
        if not isinstance(value, str) or not value:
            raise PlanningInputError(f"metadata.{key} must be a non-empty string or null")
        return value

    def optional_int(key: str, *, required: bool = False) -> int | None:
        value = raw.get(key)
        if value is None:
            if required:
                raise PlanningInputError(f"metadata.{key} is required for wealth_roadmap")
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise PlanningInputError(f"metadata.{key} must be an integer or null")
        return value

    return {
        "assumptionVersion": optional_str("assumptionVersion", required=True),
        "cmaVersion": optional_str("cmaVersion", required=True),
        "taxYear": optional_int("taxYear", required=True),
        "seed": optional_int("seed", required=True),
        "engineReference": optional_str("engineReference", f"nexus-core:{__version__}"),
        "scope": scope,
    }


def _parse_report_section(raw: Any, index: int) -> dict[str, Any]:
    """Validate one report-section input into a clean dict for ``assemble_report``."""
    if not isinstance(raw, dict):
        raise PlanningInputError(f"sections[{index}] must be an object")
    kind = raw.get("kind")
    if not isinstance(kind, str) or not kind:
        raise PlanningInputError(f"sections[{index}].kind must be a non-empty string")
    section: dict[str, Any] = {"kind": kind}

    title = raw.get("title")
    if title is not None:
        if not isinstance(title, str) or not title:
            raise PlanningInputError(f"sections[{index}].title must be a non-empty string")
        section["title"] = title

    data = raw.get("data")
    if data is not None:
        if not isinstance(data, dict):
            raise PlanningInputError(f"sections[{index}].data must be an object")
        section["data"] = data

    for list_field in ("findings", "assumptions"):
        value = raw.get(list_field)
        if value is not None:
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise PlanningInputError(
                    f"sections[{index}].{list_field} must be a list of strings"
                )
            section[list_field] = value
    return section


def _build_planning_report_tool(
    body: dict[str, Any], regime_engine: RegimeEngine
) -> dict[str, Any]:
    """``build_planning_report`` — assemble planning tool outputs into a report.

    Takes the (de-identified) outputs of the other planning tools as ``sections``
    and returns one ordered, render-ready report envelope: canonical section
    order, auto-derived findings for recognized section kinds, consolidated
    assumptions, and the comprehensive disclaimer. PII-free — it composes numeric
    tool outputs, never identity. Not a substitute for an advisor's IPS.
    """
    preset = body.get("preset", "custom")
    if not isinstance(preset, str) or preset not in _REPORT_PRESETS:
        raise PlanningInputError(f"preset must be one of {sorted(_REPORT_PRESETS)}")

    raw_sections = _require(body, "sections")
    if not isinstance(raw_sections, list) or not raw_sections:
        raise PlanningInputError("sections must be a non-empty list")
    if len(raw_sections) > _MAX_REPORT_SECTIONS:
        raise PlanningInputError(f"at most {_MAX_REPORT_SECTIONS} sections are supported")
    sections = [_parse_report_section(raw, i) for i, raw in enumerate(raw_sections)]

    title = body.get("title", "Planning Analysis Report")
    if not isinstance(title, str) or not title:
        raise PlanningInputError("title must be a non-empty string (or omitted)")

    include_regime = body.get("includeRegime", True)
    if not isinstance(include_regime, bool):
        raise PlanningInputError("includeRegime must be a boolean")
    regime: str | None = None
    if include_regime:
        raw_regime = regime_engine.classify().regime
        regime = str(getattr(raw_regime, "value", raw_regime))

    if preset == "wealth_roadmap":
        scope = body.get("scope", "focused")
        if not isinstance(scope, str) or scope not in _REPORT_SCOPES:
            raise PlanningInputError(f"scope must be one of {sorted(_REPORT_SCOPES)}")
        if "released" in body:
            raise PlanningInputError("released is private workflow state and is not accepted")
        metadata = _parse_report_metadata(body, scope)
        try:
            report = assemble_wealth_roadmap(
                sections,
                scope=scope,
                metadata=metadata,
                regime=regime,
            )
        except ValueError as exc:
            raise PlanningInputError(str(exc)) from exc
    else:
        report = assemble_report(sections, title=title, regime=regime)
    return {"report": report, "disclaimer": FULL}


_MAX_EDUCATION_STUDENTS = 12
_MAX_EDUCATION_FUNDING_YEARS = 8


def _parse_education_student(raw: Any, index: int) -> EducationStudentCase:
    if not isinstance(raw, dict):
        raise PlanningInputError(f"students[{index}] must be an object")
    subject_ref = raw.get("subjectRef", raw.get("subject_ref", f"student-{index + 1}"))
    if not isinstance(subject_ref, str):
        raise PlanningInputError(f"students[{index}].subjectRef must be a string")
    years_until_start = _as_int(raw, "yearsUntilStart")
    funding_years = _as_int(raw, "fundingYears")
    if not 0 <= years_until_start <= 80:
        raise PlanningInputError("yearsUntilStart must be an integer in [0, 80]")
    if not 1 <= funding_years <= _MAX_EDUCATION_FUNDING_YEARS:
        raise PlanningInputError(
            f"fundingYears must be an integer in [1, {_MAX_EDUCATION_FUNDING_YEARS}]"
        )
    return EducationStudentCase(
        subject_ref=subject_ref,
        annual_cost=_as_number(raw, "annualCost"),
        years_until_start=years_until_start,
        funding_years=funding_years,
        current_savings=_opt_num(raw, "currentSavings", 0.0),
        monthly_contribution=_opt_num(raw, "monthlyContribution", 0.0),
    )


def education_funding_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``education_funding`` — cost FV + education savings-need solver."""

    raw_students = _require(body, "students")
    if not isinstance(raw_students, list) or not raw_students:
        raise PlanningInputError("students must be a non-empty list")
    if len(raw_students) > _MAX_EDUCATION_STUDENTS:
        raise PlanningInputError(f"students must have at most {_MAX_EDUCATION_STUDENTS} entries")
    try:
        result = education_funding(
            students=[_parse_education_student(raw, i) for i, raw in enumerate(raw_students)],
            tuition_inflation=_as_number(body, "tuitionInflation"),
            after_tax_return=_as_number(body, "afterTaxReturn"),
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc
    return education_result_to_wire(result)


def education_vehicle_rules_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``education_vehicle_rules`` — reference 529/Coverdell/UGMA-UTMA table."""

    tax_year = body.get("taxYear", DEFAULT_TAX_YEAR)
    if isinstance(tax_year, bool) or not isinstance(tax_year, int):
        raise PlanningInputError("taxYear must be an integer")
    try:
        rules = reference_education_vehicle_rules(tax_year)
    except TableError as exc:
        raise PlanningInputError(str(exc)) from exc
    return {
        "taxYear": tax_year,
        "tableYear": rules[0].tax_year if rules else tax_year,
        "tableVersion": rules[0].table_version if rules else "empty",
        "source": rules[0].source if rules else "empty",
        "lastVerified": rules[0].last_verified if rules else None,
        "rules": [
            {
                "taxYear": rule.tax_year,
                "vehicle": rule.vehicle,
                "label": rule.label,
                "contributionLimit": rule.contribution_limit,
                "annualGiftExclusion": rule.annual_gift_exclusion,
                "fiveYearSuperfundingSingle": rule.five_year_superfunding_single,
                "fiveYearSuperfundingMarriedJoint": (rule.five_year_superfunding_married_joint),
                "magiPhaseoutSingle": rule.magi_phaseout_single,
                "magiPhaseoutMarriedJoint": rule.magi_phaseout_married_joint,
                "qualifiedDistributionTreatment": rule.qualified_distribution_treatment,
                "nonqualifiedDistributionPenaltyRate": (
                    rule.nonqualified_distribution_penalty_rate
                ),
                "notes": list(rule.notes),
                "tableVersion": rule.table_version,
                "source": rule.source,
                "lastVerified": rule.last_verified,
            }
            for rule in rules
        ],
    }


def _resolve_seed(body: dict[str, Any]) -> int:
    """Return the seed to use: the supplied non-negative int, or a fresh one."""
    seed = body.get("seed")
    if seed is None:
        return secrets.randbelow(_MAX_SEED)
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= _MAX_SEED:
        raise PlanningInputError(f"seed must be an integer in [0, {_MAX_SEED}] or null")
    return seed


def _validate_asset_classes(body: dict[str, Any], *, require_lambda: bool) -> list[dict[str, Any]]:
    """Validate the ``assetClasses`` list; require a numeric ``lambda`` when asked."""
    raw = _require(body, "assetClasses")
    if not isinstance(raw, list) or not raw:
        raise PlanningInputError("assetClasses must be a non-empty list")
    if len(raw) > _MAX_ASSET_CLASSES:
        raise PlanningInputError(f"assetClasses must have at most {_MAX_ASSET_CLASSES} entries")
    for asset in raw:
        if not isinstance(asset, dict) or not isinstance(asset.get("id"), str):
            raise PlanningInputError("each assetClass must be an object with a string id")
        if require_lambda:
            lam = asset.get("lambda")
            if isinstance(lam, bool) or not isinstance(lam, (int, float)):
                raise PlanningInputError(
                    f"assetClass '{asset.get('id')}' requires a numeric lambda (for emf_regime)"
                )
    return raw


def _regime_return_generator_tool(
    body: dict[str, Any], regime_engine: RegimeEngine
) -> dict[str, Any]:
    """``regime_return_generator`` — live current regime + transition matrix + cache key."""
    _validate_asset_classes(body, require_lambda=True)
    horizon = _as_int(body, "horizonYears")
    if not 1 <= horizon <= 200:
        raise PlanningInputError("horizonYears must be an integer in [1, 200]")
    seed_used = _resolve_seed(body)
    result = regime_engine.classify()
    return {
        "currentRegime": to_generic_regime(result.regime),
        "transitionMatrix": transition_matrix(),
        "pathCacheKey": path_cache_key(seed_used),
        "seedUsed": seed_used,
    }


def _num_field(asset: dict[str, Any], key: str) -> float:
    value = asset.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanningInputError(f"assetClass '{asset.get('id')}' field '{key}' must be a number")
    return float(value)


def _blended_weights(accounts: Any, asset_ids: list[str]) -> tuple[list[float], float]:
    """Validate accounts and return (blended portfolio weights, total balance)."""
    if not isinstance(accounts, list) or not accounts:
        raise PlanningInputError("accounts must be a non-empty list")
    id_set = set(asset_ids)
    weighted = dict.fromkeys(asset_ids, 0.0)
    total = 0.0
    for acct in accounts:
        if not isinstance(acct, dict):
            raise PlanningInputError("each account must be an object")
        balance = acct.get("balance")
        if isinstance(balance, bool) or not isinstance(balance, (int, float)) or balance < 0:
            raise PlanningInputError("account balance must be a non-negative number")
        allocation = acct.get("allocation")
        if not isinstance(allocation, dict) or not allocation:
            raise PlanningInputError("account allocation must be a non-empty object")
        weight_sum = 0.0
        for asset_id, weight in allocation.items():
            if asset_id not in id_set:
                raise PlanningInputError(
                    f"account allocation references undeclared asset class '{asset_id}'"
                )
            if isinstance(weight, bool) or not isinstance(weight, (int, float)):
                raise PlanningInputError("allocation weights must be numbers")
            weight_sum += weight
            weighted[asset_id] += float(balance) * float(weight)
        if abs(weight_sum - 1.0) > 1e-6:
            raise PlanningInputError(
                f"allocation for {acct.get('type')} account sums to {weight_sum:.4f}, must sum to 1"
            )
        total += float(balance)
    if total <= 0:
        raise PlanningInfeasibleError("total portfolio balance must be positive")
    return [weighted[aid] / total for aid in asset_ids], total


def _as_optional_age(entry: dict[str, Any], key: str, default: int) -> int:
    value = entry.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= 120:
        raise PlanningInputError(f"spendSchedule {key} must be an integer age in [1, 120]")
    return value


def _parse_spend_schedule(body: dict[str, Any]) -> list[_SpendScheduleEntry]:
    """Parse optional gross-spend adjustments.

    ``annualSpend`` remains the base first-year spend grown by ``spendColaRate``.
    Schedule entries modify that gross spend after retirementAge and before
    guaranteed income is netted out:

    - ``delta`` (default): add/subtract a recurring amount over an age range.
    - ``override``: replace gross spend over an age range.
    - ``one_time``: add/subtract once at ``startAge``.
    """
    raw = body.get("spendSchedule", [])
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise PlanningInputError("spendSchedule must be a list")

    parsed: list[_SpendScheduleEntry] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise PlanningInputError("each spendSchedule entry must be an object")
        mode = entry.get("mode", "delta")
        if not isinstance(mode, str) or mode not in _SPEND_SCHEDULE_MODES:
            raise PlanningInputError("spendSchedule mode must be one of delta, override, one_time")
        start_age = _as_optional_age(entry, "startAge", 0)
        end_age = _as_optional_age(entry, "endAge", start_age)
        if end_age < start_age:
            raise PlanningInputError("spendSchedule endAge must be >= startAge")
        amount = entry.get("amount")
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            raise PlanningInputError("spendSchedule amount must be a number")
        if mode == "override" and amount < 0:
            raise PlanningInputError("spendSchedule override amount must be non-negative")
        cola_rate = entry.get("colaRate", 0.0)
        if isinstance(cola_rate, bool) or not isinstance(cola_rate, (int, float)):
            raise PlanningInputError("spendSchedule colaRate must be a number")
        parsed.append(
            _SpendScheduleEntry(
                mode=mode,
                start_age=start_age,
                end_age=start_age if mode == "one_time" else end_age,
                amount=float(amount),
                cola_rate=float(cola_rate),
            )
        )
    return parsed


def _apply_spend_schedule(
    *,
    base_spend: float,
    age: int,
    entries: list[_SpendScheduleEntry],
) -> float:
    spend = base_spend
    override_seen = False
    for entry in entries:
        if not entry.start_age <= age <= entry.end_age:
            continue
        amount = entry.amount * (1.0 + entry.cola_rate) ** (age - entry.start_age)
        if entry.mode == "override":
            if override_seen:
                raise PlanningInputError("spendSchedule override entries must not overlap")
            spend = amount
            override_seen = True
        else:
            spend += amount
    return spend


def _parse_ltc_shock(
    body: dict[str, Any],
    *,
    default_cost_inflation: float,
) -> LongTermCareShock | None:
    raw = body.get("ltcShock")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise PlanningInputError("ltcShock must be an object or omitted")
    extra = set(raw) - _LTC_SHOCK_ALLOWED
    if extra:
        raise PlanningInputError(
            f"ltcShock only accepts {', '.join(sorted(_LTC_SHOCK_ALLOWED))}; got {sorted(extra)}"
        )
    onset_age = raw.get("onsetAge")
    duration_years = raw.get("durationYears")
    annual_cost = raw.get("annualCost")
    if (
        isinstance(onset_age, bool)
        or not isinstance(onset_age, int)
        or isinstance(duration_years, bool)
        or not isinstance(duration_years, int)
        or isinstance(annual_cost, bool)
        or not isinstance(annual_cost, (int, float))
    ):
        raise PlanningInputError(
            "ltcShock needs integer onsetAge, numeric annualCost, and integer durationYears"
        )
    cost_inflation = raw.get("costInflation", default_cost_inflation)
    if isinstance(cost_inflation, bool) or not isinstance(cost_inflation, (int, float)):
        raise PlanningInputError("ltcShock.costInflation must be a number or omitted")
    try:
        return make_ltc_shock(
            onset_age=onset_age,
            annual_cost=float(annual_cost),
            duration_years=duration_years,
            cost_inflation=float(cost_inflation),
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def _goal_priority(raw: dict[str, Any], index: int) -> int:
    priority = raw.get("priority")
    if priority is not None:
        if isinstance(priority, bool) or not isinstance(priority, int) or not 1 <= priority <= 100:
            raise PlanningInputError(f"goals[{index}].priority must be an integer in [1, 100]")
        return priority
    tier = raw.get("tier", raw.get("importance", "want"))
    if not isinstance(tier, str) or tier not in _GOAL_TIER_PRIORITIES:
        raise PlanningInputError(
            f"goals[{index}].tier must be one of {', '.join(_GOAL_TIER_PRIORITIES)}"
        )
    return _GOAL_TIER_PRIORITIES[tier]


def _is_opaque_ref(value: str) -> bool:
    return (
        1 <= len(value) <= 80
        and all(ch in _OPAQUE_REF_ALLOWED_CHARS for ch in value)
        and any(ch.isdigit() or ch in "._:-" for ch in value)
    )


def _parse_monte_carlo_goal_schedule(
    body: dict[str, Any],
    *,
    current_age: int,
    years: int,
) -> list[dict[str, Any]]:
    """Convert optional goal list into ordered one/multi-year spend additions.

    Each goal is de-identified by opaque ``id``, sorted by priority -> earlier
    year -> input order, and emitted as explicit schedule rows. The engine uses
    these rows for path-level priority funding, and the wrapper echoes them for
    audit/replay.
    """
    raw_goals = body.get("goals", [])
    if raw_goals is None:
        return []
    if not isinstance(raw_goals, list):
        raise PlanningInputError("goals must be a list or omitted")
    if len(raw_goals) > _MAX_GOALS:
        raise PlanningInputError(f"at most {_MAX_GOALS} goals are supported")

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_goals):
        if not isinstance(raw, dict):
            raise PlanningInputError(f"goals[{index}] must be an object")
        goal_id = raw.get("id")
        if not isinstance(goal_id, str) or not _is_opaque_ref(goal_id):
            raise PlanningInputError(
                f"goals[{index}].id must be an opaque token of 1-80 letters, digits, '.', '_', ':', or '-'"
            )
        if goal_id in seen_ids:
            raise PlanningInputError(f"duplicate goal id '{goal_id}'")
        seen_ids.add(goal_id)
        target = raw.get("targetAmount")
        if (
            isinstance(target, bool)
            or not isinstance(target, (int, float))
            or not math.isfinite(float(target))
            or target < 0
        ):
            raise PlanningInputError(f"goals[{index}].targetAmount must be non-negative")
        years_to_goal = raw.get("yearsToGoal")
        if (
            isinstance(years_to_goal, bool)
            or not isinstance(years_to_goal, int)
            or not 0 <= years_to_goal < years
        ):
            raise PlanningInputError(
                f"goals[{index}].yearsToGoal must be an integer inside the Monte Carlo horizon"
            )
        funding_years = raw.get("fundingYears", 1)
        if (
            isinstance(funding_years, bool)
            or not isinstance(funding_years, int)
            or not 1 <= funding_years <= 40
        ):
            raise PlanningInputError(f"goals[{index}].fundingYears must be an integer in [1, 40]")
        if years_to_goal + funding_years > years:
            raise PlanningInputError(f"goals[{index}] funding years extend beyond horizonAge")
        inflation = raw.get("inflationRate", 0.0)
        if (
            isinstance(inflation, bool)
            or not isinstance(inflation, (int, float))
            or not math.isfinite(float(inflation))
            or inflation <= -1
        ):
            raise PlanningInputError(f"goals[{index}].inflationRate must be a number > -1")
        priority = _goal_priority(raw, index)
        annual_base = float(target) / funding_years
        for funding_index in range(funding_years):
            projection_index = years_to_goal + funding_index
            amount = annual_base * (1.0 + float(inflation)) ** projection_index
            rows.append(
                {
                    "id": goal_id,
                    "priority": priority,
                    "inputOrder": index,
                    "fundingYearIndex": funding_index,
                    "projectionYear": projection_index + 1,
                    "age": current_age + projection_index,
                    "amount": round(amount, 2),
                }
            )
    rows.sort(
        key=lambda row: (
            int(row["priority"]),
            int(row["projectionYear"]),
            int(row["inputOrder"]),
            int(row["fundingYearIndex"]),
        )
    )
    return rows


_SPENDING_CURVES = ("flat", "blanchett_smile")
_GUARDRAIL_PRESETS = ("classic", "fitzpatrick_tharp")


def _parse_spending_curve(body: dict[str, Any]) -> str:
    raw = body.get("spendingCurve")
    if raw is None:
        return "flat"
    if not isinstance(raw, str) or raw not in _SPENDING_CURVES:
        raise PlanningInputError(f"spendingCurve must be one of {', '.join(_SPENDING_CURVES)}")
    return raw


def _spending_curve_multiplier(age: int, retirement_age: int, curve: str) -> float:
    """Blanchett (2014) Retirement Spending Smile real multiplier by age.

    - ``flat``: 1.0 across all retirement years.
    - ``blanchett_smile``: 1.00 at retirement, gently eases to 0.87 around
      retirement+15 (slow-go years), then lifts smoothly to 0.95 by
      retirement+30 (late-life healthcare uptick). Deterministic, pure cosine.
    """
    if curve != "blanchett_smile" or age <= retirement_age:
        return 1.0
    t = age - retirement_age
    if t <= 15:
        return round(0.935 + 0.065 * math.cos(math.pi * t / 15.0), 6)
    u = min(1.0, (t - 15) / 15.0)
    return round(0.91 - 0.04 * math.cos(math.pi * u), 6)


def _spending_schedule_preview(
    *,
    current_age: int,
    retirement_age: int,
    years: int,
    annual_spend: float,
    spend_cola: float,
    curve: str,
) -> list[dict[str, Any]]:
    preview: list[dict[str, Any]] = []
    for year in range(years):
        age = current_age + year
        if age < retirement_age:
            continue
        mult = _spending_curve_multiplier(age, retirement_age, curve)
        nominal = round(annual_spend * mult * (1.0 + spend_cola) ** year, 2)
        preview.append(
            {
                "yearIndex": year,
                "age": age,
                "realMultiplier": mult,
                "nominalSpend": nominal,
            }
        )
    return preview


def _net_spend_schedule(
    *,
    current_age: int,
    retirement_age: int,
    years: int,
    annual_spend: float,
    spend_cola: float,
    body: dict[str, Any],
    ltc_shock: LongTermCareShock | None = None,
    annual_contribution: float = 0.0,
    contribution_cola: float = 0.0,
) -> list[float]:
    """Per-year net withdrawal: 0 while accumulating (age < retirementAge), then
    COLA-grown spend minus active guaranteed income once decumulating.

    ``annual_contribution`` (default 0 — the historical behavior, byte-identical)
    models retirement saving during the accumulation years as a NEGATIVE net draw,
    i.e. a portfolio inflow the decumulation engine adds before growth each year.
    This runs through the real Monte Carlo engine (a negative ``this_w`` is a
    contribution, not a special case) — it is NOT a deterministic approximation.
    """
    incomes = body.get("guaranteedIncome", [])
    if not isinstance(incomes, list):
        raise PlanningInputError("guaranteedIncome must be a list")
    parsed: list[tuple[float, int, float]] = []
    for income in incomes:
        if not isinstance(income, dict):
            raise PlanningInputError("each guaranteedIncome must be an object")
        amount = income.get("annualAmount")
        start = income.get("startAge")
        cola = income.get("colaRate", 0.0)
        if (
            isinstance(amount, bool)
            or not isinstance(amount, (int, float))
            or isinstance(start, bool)
            or not isinstance(start, int)
            or isinstance(cola, bool)
            or not isinstance(cola, (int, float))
        ):
            raise PlanningInputError(
                "guaranteedIncome needs numeric annualAmount, integer startAge, numeric colaRate"
            )
        parsed.append((float(amount), start, float(cola)))

    spend_entries = _parse_spend_schedule(body)
    spending_curve = _parse_spending_curve(body)
    schedule: list[float] = []
    ltc_costs = ltc_shock_schedule(ltc_shock, current_age=current_age, years=years)
    for year in range(years):
        age = current_age + year
        ltc_cost = ltc_costs[year]
        if age < retirement_age:
            if annual_contribution:
                # Accumulation with saving: a negative net draw = a portfolio inflow.
                schedule.append(-annual_contribution * (1.0 + contribution_cola) ** year + ltc_cost)
            else:
                schedule.append(ltc_cost)  # accumulation: shock costs still stress assets
            continue
        mult = _spending_curve_multiplier(age, retirement_age, spending_curve)
        spend = annual_spend * mult * (1.0 + spend_cola) ** year
        spend = _apply_spend_schedule(base_spend=spend, age=age, entries=spend_entries)
        spend += ltc_cost
        income_total = sum(
            amount * (1.0 + cola) ** (age - start) for amount, start, cola in parsed if age >= start
        )
        schedule.append(spend - income_total)
    return schedule


def _build_correlation(
    body: dict[str, Any], asset_ids: list[str], market: MarketDataProvider
) -> list[list[float]]:
    """Use the client's correlations if given, else self-estimate via the same
    Ledoit-Wolf estimator correlation_matrix exposes (proxy-mapped ids only;
    unmapped ids default to uncorrelated)."""
    provided = body.get("correlations")
    if isinstance(provided, dict):
        return [
            [1.0 if a == b else float(provided.get(a, {}).get(b, 0.0)) for b in asset_ids]
            for a in asset_ids
        ]
    if provided is not None:
        raise PlanningInputError("correlations must be an object or null")

    estimated: dict[str, dict[str, float]] = {}
    proxies = proxy_tickers()
    mapped = {aid: proxies[aid] for aid in asset_ids if aid in proxies}
    if len(mapped) >= 2:
        try:
            returns_by_id, _ = _fetch_aligned_returns(
                market, mapped, lookback=_DEFAULT_LOOKBACK_DAYS
            )
            estimated = correlation_matrix(returns_by_id, shrinkage=True)
        except PlanningInfeasibleError:
            estimated = {}
    return [
        [1.0 if a == b else float(estimated.get(a, {}).get(b, 0.0)) for b in asset_ids]
        for a in asset_ids
    ]


def _parse_guardrails(body: dict[str, Any], *, spend_cola: float) -> GuardrailParams | None:
    """Parse the optional Guyton-Klinger guardrail config; None ⇒ static withdrawal.

    Inflation defaults to the plan's ``spendColaRate`` so a guardrail run inflates
    at the same rate the static plan would, absent an explicit override.
    """
    raw = body.get("guardrails")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise PlanningInputError("guardrails must be an object or null")
    if raw.get("rule", "guyton_klinger") != "guyton_klinger":
        raise PlanningInputError("guardrails.rule must be 'guyton_klinger'")
    inflation = _opt_num(raw, "inflation", spend_cola)
    band = _opt_num(raw, "band", 0.20)
    raise_pct = _opt_num(raw, "raise", 0.10)
    cut = _opt_num(raw, "cut", 0.10)
    if not 0.0 < band < 1.0:
        raise PlanningInputError("guardrails.band must be in (0, 1)")
    if not 0.0 <= raise_pct < 1.0 or not 0.0 <= cut < 1.0:
        raise PlanningInputError("guardrails.raise and guardrails.cut must be in [0, 1)")
    if not math.isfinite(inflation):  # NaN/inf would poison the spending bands
        raise PlanningInputError("guardrails.inflation must be finite")
    if inflation < 0.0:
        raise PlanningInputError("guardrails.inflation must be non-negative")
    freeze = raw.get("freezeAfterLoss", True)
    if not isinstance(freeze, bool):
        raise PlanningInputError("guardrails.freezeAfterLoss must be a boolean")
    final_years = raw.get("preservationFinalYears", 15)
    if isinstance(final_years, bool) or not isinstance(final_years, int) or final_years < 0:
        raise PlanningInputError("guardrails.preservationFinalYears must be a non-negative integer")
    return GuardrailParams(
        inflation=inflation,
        band=band,
        raise_pct=raise_pct,
        cut=cut,
        freeze_after_loss=freeze,
        preservation_final_years=final_years,
    )


@dataclass(frozen=True)
class _MonteCarloContext:
    """A parsed, ready-to-run decumulation body.

    Everything the ``monte_carlo_decumulation`` engine needs, parsed ONCE — so the
    goal solver can evaluate many candidate values in-process (rebuilding only the
    per-iteration ``net_spend_by_year`` / ``initial_balance``) without re-parsing,
    re-validating, or re-fetching the (network-bound) correlation matrix. ``body``
    is retained so the solver can rebuild the net-spend schedule against a
    different spend / retirement age / contribution.
    """

    years: int
    current_age: int
    weights: list[float]
    means: list[float]
    vols: list[float]
    lambdas: list[float]
    correlation: list[list[float]]
    return_model: str
    paths: int
    seed: int
    regime_seed: int
    current_regime: str
    retirement_age: int
    annual_spend: float
    spend_cola: float
    healthcare_inflation_rate: float
    ltc_shock: LongTermCareShock | None
    initial_balance: float
    net_spend: list[float]
    net_spend_without_ltc_shock: list[float]
    guardrails: GuardrailParams | None
    goal_funding_schedule: list[dict[str, Any]]
    body: dict[str, Any]


def _prepare_monte_carlo(
    body: dict[str, Any], market: MarketDataProvider, regime_engine: RegimeEngine
) -> _MonteCarloContext:
    """Parse + validate a decumulation body into a reusable :class:`_MonteCarloContext`.

    This is the full parsing/validation of ``monte_carlo_decumulation`` (identical
    order + messages), factored out so both the tool and the solver share one
    dispatch. The returned context carries the base ``net_spend`` + ``guardrails``
    so the tool runs unchanged; the solver overrides the varied field per iteration.
    """
    if "household" in body:
        raise PlanningInputError("household scope requires monte_carlo_decumulation")
    current_age = _as_int(body, "currentAge")
    horizon_age = _as_int(body, "horizonAge")
    if not 0 < current_age < horizon_age <= 120:
        raise PlanningInputError("ages must satisfy 0 < currentAge < horizonAge <= 120")
    years = horizon_age - current_age

    return_model = _as_str(body, "returnModel")
    if return_model not in _RETURN_MODELS:
        raise PlanningInputError(f"returnModel must be one of {', '.join(_RETURN_MODELS)}")

    asset_classes = _validate_asset_classes(body, require_lambda=return_model == "emf_regime")
    asset_ids = [str(a["id"]) for a in asset_classes]
    if len(set(asset_ids)) != len(asset_ids):
        raise PlanningInputError("asset class ids must be unique")
    means = [_num_field(a, "expectedReturn") for a in asset_classes]
    vols = [_num_field(a, "volatility") for a in asset_classes]
    if any(v < 0 for v in vols):
        raise PlanningInputError("asset volatility must be non-negative")
    lambdas = [
        float(a.get("lambda", 0.0)) if isinstance(a.get("lambda"), (int, float)) else 0.0
        for a in asset_classes
    ]

    # Optional retirementAge: the portfolio accumulates until then, adding any
    # optional annualContribution each year (applied by the tool, not here),
    # then decumulates. Omitted ⇒ currentAge (withdraw from the start).
    retirement_age = body.get("retirementAge")
    if retirement_age is None:
        retirement_age = current_age
    elif (
        isinstance(retirement_age, bool)
        or not isinstance(retirement_age, int)
        or not current_age <= retirement_age <= horizon_age
    ):
        raise PlanningInputError(
            "retirementAge must be an integer with currentAge <= retirementAge <= horizonAge"
        )

    weights, initial_balance = _blended_weights(body.get("accounts"), asset_ids)
    annual_spend = _as_number(body, "annualSpend")
    if annual_spend < 0:
        raise PlanningInputError("annualSpend must be non-negative")
    spend_cola = body.get("spendColaRate", 0.0)
    if isinstance(spend_cola, bool) or not isinstance(spend_cola, (int, float)):
        raise PlanningInputError("spendColaRate must be a number")
    healthcare_inflation_rate = _optional_number(body, "healthcareInflationRate", float(spend_cola))
    ltc_shock = _parse_ltc_shock(body, default_cost_inflation=healthcare_inflation_rate)
    net_spend = _net_spend_schedule(
        current_age=current_age,
        retirement_age=retirement_age,
        years=years,
        annual_spend=annual_spend,
        spend_cola=float(spend_cola),
        body=body,
        ltc_shock=ltc_shock,
    )
    net_spend_without_ltc_shock = _net_spend_schedule(
        current_age=current_age,
        retirement_age=retirement_age,
        years=years,
        annual_spend=annual_spend,
        spend_cola=float(spend_cola),
        body=body,
        ltc_shock=None,
    )
    goal_funding_schedule = _parse_monte_carlo_goal_schedule(
        body, current_age=current_age, years=years
    )
    guardrails = _parse_guardrails(body, spend_cola=float(spend_cola))
    if guardrails is not None and ltc_shock is not None:
        raise PlanningInputError(
            "ltcShock and guardrails are not combined in this version; run the LTC stress "
            "and Guyton-Klinger guardrail analysis as separate scenarios"
        )

    paths = body.get("paths", 10000)
    if isinstance(paths, bool) or not isinstance(paths, int) or not 1 <= paths <= _MC_MAX_PATHS:
        raise PlanningInputError(f"paths must be an integer in [1, {_MC_MAX_PATHS}]")
    # Bound the (paths, years, n_assets) simulation-array allocation (H8).
    if paths * years * len(asset_classes) > _MC_MAX_CELLS:
        raise PlanningInputError(
            "paths * years * assetClasses exceeds the simulation-cell budget; "
            "reduce paths, the horizon, or the number of asset classes"
        )

    correlation = _build_correlation(body, asset_ids, market)
    seed_used = _resolve_seed(body)
    cache_seed = seed_from_cache_key(body.get("pathCacheKey"))
    regime_seed = cache_seed if cache_seed is not None else seed_used
    current_regime = "expansion"
    if return_model == "emf_regime":
        current_regime = to_generic_regime(regime_engine.classify().regime)

    return _MonteCarloContext(
        years=years,
        current_age=current_age,
        weights=weights,
        means=means,
        vols=vols,
        lambdas=lambdas,
        correlation=correlation,
        return_model=return_model,
        paths=paths,
        seed=seed_used,
        regime_seed=regime_seed,
        current_regime=current_regime,
        retirement_age=retirement_age,
        annual_spend=annual_spend,
        spend_cola=float(spend_cola),
        healthcare_inflation_rate=healthcare_inflation_rate,
        ltc_shock=ltc_shock,
        initial_balance=initial_balance,
        net_spend=net_spend,
        net_spend_without_ltc_shock=net_spend_without_ltc_shock,
        guardrails=guardrails,
        goal_funding_schedule=goal_funding_schedule,
        body=body,
    )


def _run_monte_carlo(
    ctx: _MonteCarloContext,
    *,
    initial_balance: float,
    net_spend_by_year: list[float],
    paths: int | None = None,
    guardrails: GuardrailParams | None = None,
    report_age: bool = True,
) -> dict[str, Any]:
    """Run one in-process decumulation over a prepared context.

    Only ``initial_balance`` / ``net_spend_by_year`` (and optionally the path
    count) vary per solver iteration; everything else is reused. The pinned
    ``seed`` + ``regime_seed`` make the success curve smooth across iterations.
    """
    return monte_carlo_decumulation(
        years=ctx.years,
        weights=ctx.weights,
        means=ctx.means,
        vols=ctx.vols,
        lambdas=ctx.lambdas,
        correlation=ctx.correlation,
        initial_balance=initial_balance,
        net_spend_by_year=net_spend_by_year,
        return_model=ctx.return_model,
        paths=ctx.paths if paths is None else paths,
        seed=ctx.seed,
        regime_seed=ctx.regime_seed,
        current_regime=ctx.current_regime,
        current_age=ctx.current_age if report_age else None,
        guardrails=guardrails,
        goal_funding_schedule=ctx.goal_funding_schedule,
    )


def _mc_success(
    ctx: _MonteCarloContext,
    *,
    initial_balance: float,
    net_spend_by_year: list[float],
    paths: int | None = None,
) -> float:
    """The scalar success probability of one in-process run (the solver evaluate)."""
    result = _run_monte_carlo(
        ctx, initial_balance=initial_balance, net_spend_by_year=net_spend_by_year, paths=paths
    )
    return float(result["successProbability"])


def _single_person_contribution(
    body: dict[str, Any], ctx: _MonteCarloContext
) -> dict[str, Any] | None:
    """The optional flat nominal ``annualContribution`` saved each year before
    ``retirementAge``, as the household scope models it. None when absent or 0."""
    message = "annualContribution must be a finite number >= 0 or omitted"
    value = body.get("annualContribution", 0)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanningInputError(message)
    try:
        amount = float(value)
    except OverflowError as exc:  # an integer too large for a float
        raise PlanningInputError(message) from exc
    if not math.isfinite(amount) or amount < 0:
        raise PlanningInputError(message)
    if not amount:
        return None
    if ctx.retirement_age <= ctx.current_age:
        raise PlanningInputError("annualContribution needs retirementAge after currentAge")
    return {
        "annualAmount": amount,
        "firstAge": ctx.current_age,
        "lastAge": ctx.retirement_age - 1,
    }


def _monte_carlo_decumulation_tool(
    body: dict[str, Any], market: MarketDataProvider, regime_engine: RegimeEngine
) -> dict[str, Any]:
    """``monte_carlo_decumulation`` — the primary decumulation simulation."""
    report_age = True
    contribution = None
    marker = "householdContribution"
    if "household" in body:
        body, report_age, contribution = household_request(body)
    ctx = _prepare_monte_carlo(body, market, regime_engine)
    if contribution is None:
        contribution = _single_person_contribution(body, ctx)
        marker = "annualContribution"
    net_spend = ctx.net_spend
    net_spend_without_ltc_shock = ctx.net_spend_without_ltc_shock
    if contribution is not None:
        # Every run of this call (guardrails, goals and the ltcShock baseline
        # included) uses the schedule with the saving in it.
        amount = contribution["annualAmount"]
        net_spend = _schedule_for(ctx, annual_contribution=amount)
        net_spend_without_ltc_shock = _schedule_for(
            replace(ctx, ltc_shock=None), annual_contribution=amount
        )
    result = _run_monte_carlo(
        ctx,
        initial_balance=ctx.initial_balance,
        net_spend_by_year=net_spend,
        guardrails=ctx.guardrails,
        report_age=report_age,
    )
    if contribution is not None:
        result[marker] = contribution
    spending_curve = _parse_spending_curve(body)
    if spending_curve != "flat":
        result["spendingCurve"] = spending_curve
        result["spendingSchedulePreview"] = _spending_schedule_preview(
            current_age=ctx.current_age,
            retirement_age=ctx.retirement_age,
            years=ctx.years,
            annual_spend=ctx.annual_spend,
            spend_cola=ctx.spend_cola,
            curve=spending_curve,
        )
    if ctx.goal_funding_schedule:
        result["goalFundingPolicy"] = {
            "mode": "priority_then_earlier_year_then_input_order",
            "basis": "path_level_priority_funding_after_base_spend_before_growth",
        }
        result["goalFundingSchedule"] = ctx.goal_funding_schedule
    if ctx.ltc_shock is not None:
        baseline = _run_monte_carlo(
            ctx,
            initial_balance=ctx.initial_balance,
            net_spend_by_year=net_spend_without_ltc_shock,
            guardrails=ctx.guardrails,
        )
        baseline_probability = float(baseline["successProbability"])
        with_shock_probability = float(result["successProbability"])
        result["ltcShock"] = ltc_shock_summary(
            ctx.ltc_shock, current_age=ctx.current_age, years=ctx.years
        )
        result["ltcShockImpact"] = {
            "basis": "same_seed_same_returns_with_vs_without_ltc_shock",
            "baselineSuccessProbability": round(baseline_probability, 4),
            "withShockSuccessProbability": round(with_shock_probability, 4),
            "successProbabilityDelta": round(with_shock_probability - baseline_probability, 4),
            "selfInsuredProbability": round(with_shock_probability, 4),
            "baselineTerminalValues": baseline["terminalValues"],
            "withShockTerminalValues": result["terminalValues"],
        }
    return result


def _total_guaranteed_income(body: dict[str, Any]) -> float:
    """Sum the (year-0 nominal) guaranteed income — a best-effort upper-bound aid.

    Used only to widen the default annual-spend ceiling so the upper bound sits
    safely in the fails-almost-surely region. The schedule builder already
    validated ``guaranteedIncome`` during :func:`_prepare_monte_carlo`.
    """
    incomes = body.get("guaranteedIncome", [])
    if not isinstance(incomes, list):
        return 0.0
    total = 0.0
    for income in incomes:
        if isinstance(income, dict):
            amount = income.get("annualAmount")
            if isinstance(amount, (int, float)) and not isinstance(amount, bool):
                total += float(amount)
    return total


def _default_solve_bounds(solve_for: str, ctx: _MonteCarloContext) -> tuple[float, float]:
    """Sensible per-variable default search bounds when ``bounds`` is omitted."""
    horizon_age = ctx.current_age + ctx.years
    if solve_for == "annual_spend":
        # 0 (always the safest) → a 25%-of-portfolio draw plus all guaranteed
        # income: a withdrawal rate that fails over any real horizon.
        return 0.0, ctx.initial_balance * 0.25 + _total_guaranteed_income(ctx.body)
    if solve_for == "annual_contribution":
        return 0.0, max(ctx.annual_spend, ctx.initial_balance * 0.25, 10_000.0)
    if solve_for == "savings_rate":
        return 0.0, 1.0
    if solve_for == "retirement_age":
        return float(ctx.current_age), float(horizon_age)
    # initial_savings: 0 → enough capital that the plan is almost surely funded.
    return 0.0, max(ctx.initial_balance * 3.0, ctx.annual_spend * ctx.years, 100_000.0)


def _parse_solve_bounds(
    body: dict[str, Any], solve_for: str, ctx: _MonteCarloContext
) -> tuple[float, float]:
    """Resolve the search bounds — caller-supplied ``bounds`` or per-variable defaults."""
    default_lo, default_hi = _default_solve_bounds(solve_for, ctx)
    raw = body.get("bounds")
    if raw is None:
        return default_lo, default_hi
    if not isinstance(raw, dict):
        raise PlanningInputError("bounds must be an object or null")
    lo = _opt_num(raw, "min", default_lo)
    hi = _opt_num(raw, "max", default_hi)
    if not hi > lo:
        raise PlanningInputError("bounds.max must be greater than bounds.min")
    if solve_for == "retirement_age":
        if lo != int(lo) or hi != int(hi):
            raise PlanningInputError("bounds for retirement_age must be whole ages")
        if lo < ctx.current_age or hi > ctx.current_age + ctx.years:
            raise PlanningInputError(
                "retirement_age bounds must satisfy currentAge <= min < max <= horizonAge"
            )
    elif solve_for == "savings_rate":
        if lo < 0.0 or hi > 1.0:
            raise PlanningInputError("savings_rate bounds must lie within [0, 1]")
    elif lo < 0.0:
        raise PlanningInputError("bounds.min must be non-negative")
    return lo, hi


def _schedule_for(
    ctx: _MonteCarloContext,
    *,
    annual_spend: float | None = None,
    retirement_age: int | None = None,
    annual_contribution: float = 0.0,
) -> list[float]:
    """Rebuild the net-spend schedule with one field overridden (cheap; no network)."""
    net_spend = _net_spend_schedule(
        current_age=ctx.current_age,
        retirement_age=ctx.retirement_age if retirement_age is None else retirement_age,
        years=ctx.years,
        annual_spend=ctx.annual_spend if annual_spend is None else annual_spend,
        spend_cola=ctx.spend_cola,
        body=ctx.body,
        ltc_shock=ctx.ltc_shock,
        annual_contribution=annual_contribution,
    )
    return net_spend


def _round_solve_x(solve_for: str, x: float) -> float | int:
    if solve_for == "retirement_age":
        return int(round(x))
    if solve_for == "savings_rate":
        return round(x, 4)
    return round(x, 2)


def _solve_goal_variable(
    ctx: _MonteCarloContext, solve_for: str, *, lo: float, hi: float, target: float
) -> tuple[SolveResult, Direction, Callable[[float], tuple[float, list[float]]]]:
    """Build the per-variable evaluate closure, run the solver, and return the result.

    The returned mapper turns a solved value into the ``(initial_balance,
    net_spend_by_year)`` pair for the full-paths confirmation run.
    """
    solve_paths = min(ctx.paths, _SOLVE_PATHS)

    if solve_for == "annual_spend":
        direction: Direction = "decreasing"

        def spend_inputs(value: float) -> tuple[float, list[float]]:
            return ctx.initial_balance, _schedule_for(ctx, annual_spend=value)

        result = solve_monotone(
            evaluate=lambda x: _mc_success(
                ctx,
                initial_balance=ctx.initial_balance,
                net_spend_by_year=_schedule_for(ctx, annual_spend=x),
                paths=solve_paths,
            ),
            lo=lo,
            hi=hi,
            target=target,
            direction=direction,
        )
        return result, direction, spend_inputs

    if solve_for == "annual_contribution":
        direction = "increasing"

        def contrib_inputs(value: float) -> tuple[float, list[float]]:
            return ctx.initial_balance, _schedule_for(ctx, annual_contribution=value)

        result = solve_monotone(
            evaluate=lambda x: _mc_success(
                ctx,
                initial_balance=ctx.initial_balance,
                net_spend_by_year=_schedule_for(ctx, annual_contribution=x),
                paths=solve_paths,
            ),
            lo=lo,
            hi=hi,
            target=target,
            direction=direction,
        )
        return result, direction, contrib_inputs

    if solve_for == "savings_rate":
        income = ctx.body.get("annualIncome")
        if isinstance(income, bool) or not isinstance(income, (int, float)) or income <= 0:
            raise PlanningInputError(
                "solveFor 'savings_rate' requires a positive numeric 'annualIncome' in the body"
            )
        income_f = float(income)
        direction = "increasing"

        def rate_inputs(value: float) -> tuple[float, list[float]]:
            return ctx.initial_balance, _schedule_for(ctx, annual_contribution=value * income_f)

        result = solve_monotone(
            evaluate=lambda x: _mc_success(
                ctx,
                initial_balance=ctx.initial_balance,
                net_spend_by_year=_schedule_for(ctx, annual_contribution=x * income_f),
                paths=solve_paths,
            ),
            lo=lo,
            hi=hi,
            target=target,
            direction=direction,
        )
        return result, direction, rate_inputs

    if solve_for == "retirement_age":
        direction = "increasing"

        def age_inputs(value: float) -> tuple[float, list[float]]:
            return ctx.initial_balance, _schedule_for(ctx, retirement_age=int(round(value)))

        result = solve_integer_monotone(
            evaluate=lambda x: _mc_success(
                ctx,
                initial_balance=ctx.initial_balance,
                net_spend_by_year=_schedule_for(ctx, retirement_age=int(round(x))),
                paths=solve_paths,
            ),
            lo=int(round(lo)),
            hi=int(round(hi)),
            target=target,
            direction=direction,
        )
        return result, direction, age_inputs

    # initial_savings: only the starting balance varies; the schedule is fixed.
    direction = "increasing"

    def balance_inputs(value: float) -> tuple[float, list[float]]:
        return value, ctx.net_spend

    result = solve_monotone(
        evaluate=lambda x: _mc_success(
            ctx,
            initial_balance=x,
            net_spend_by_year=ctx.net_spend,
            paths=solve_paths,
        ),
        lo=lo,
        hi=hi,
        target=target,
        direction=direction,
    )
    return result, direction, balance_inputs


def _solve_goal_tool(
    body: dict[str, Any], market: MarketDataProvider, regime_engine: RegimeEngine
) -> dict[str, Any]:
    """``solve_goal`` — solve one plan variable to a target success probability.

    Parses ``{ solveFor, targetSuccess, bounds?, ...baseMonteCarloBody }``, closes
    an evaluate over the in-process decumulation engine (pinned seed + reduced
    paths during the search), monotone-bisects to the target, then runs ONE
    full-paths confirmation at the solved value. Numbers + enums only — an
    illustration, not advice.
    """
    solve_for = _as_str(body, "solveFor")
    if solve_for not in _SOLVE_FOR:
        raise PlanningInputError(f"solveFor must be one of {', '.join(_SOLVE_FOR)}")
    target = _as_number(body, "targetSuccess")
    if not 0.0 < target <= 1.0:
        raise PlanningInputError("targetSuccess must be a number in (0, 1]")

    # The remaining body is a full monte_carlo_decumulation request. Pin the seed
    # (unless the caller pinned their own) so the success curve is smooth.
    mc_body = {k: v for k, v in body.items() if k not in {"solveFor", "targetSuccess", "bounds"}}
    mc_body.setdefault("seed", _SOLVE_SEED)
    ctx = _prepare_monte_carlo(mc_body, market, regime_engine)

    lo, hi = _parse_solve_bounds(body, solve_for, ctx)
    result, direction, to_inputs = _solve_goal_variable(ctx, solve_for, lo=lo, hi=hi, target=target)

    # One authoritative confirmation at the solved value, at full paths.
    confirm_balance, confirm_net = to_inputs(result.solved_value)
    confirm = _run_monte_carlo(
        ctx, initial_balance=confirm_balance, net_spend_by_year=confirm_net, paths=ctx.paths
    )
    achieved = round(float(confirm["successProbability"]), 4)

    response: dict[str, Any] = {
        "solveFor": solve_for,
        "targetSuccess": round(target, 4),
        "feasible": result.feasible,
        "boundHit": result.bound_hit,
        "solvedValue": _round_solve_x(solve_for, result.solved_value),
        "achievedSuccess": achieved,
        "direction": direction,
        "bounds": {
            "min": _round_solve_x(solve_for, lo),
            "max": _round_solve_x(solve_for, hi),
        },
        "iterations": result.iterations,
        "pathsSearch": min(ctx.paths, _SOLVE_PATHS),
        "pathsConfirm": ctx.paths,
        "seedUsed": ctx.seed,
        "successCurve": [
            {
                "x": _round_solve_x(solve_for, point.x),
                "successProbability": point.success_probability,
            }
            for point in result.success_curve
        ],
        "terminalValues": confirm["terminalValues"],
    }
    if ctx.goal_funding_schedule:
        response["goalFundingPolicy"] = {
            "mode": "priority_then_earlier_year_then_input_order",
            "basis": "path_level_priority_funding_after_base_spend_before_growth",
        }
        response["goalFundingSchedule"] = ctx.goal_funding_schedule
        response["goalFunding"] = confirm.get("goalFunding")
    if solve_for in ("annual_contribution", "savings_rate"):
        # Accumulation modeled as a real in-engine inflow — an exact run, not an
        # FV approximation. Surfaced as an enum so the method is auditable.
        response["savingsMethod"] = "net_spend_inflow"
    if not result.feasible:
        # Target sits above the achievable ceiling within bounds → the confirmed
        # success at the boundary IS the best this plan can do (never raise).
        response["bestAchievable"] = achieved
    return response


# ── Risk-based guardrails (risk_based_guardrails) ────────────────────────────
# Probability-of-success guardrails: where the household sits against an upper
# and lower success threshold, the portfolio values that would cross each one,
# and the annual spending change that returns the plan to its target success.
# Every number comes from the SAME in-process decumulation engine and pinned
# seed as solve_goal; no second simulation exists. Advisor analysis only.
_GUARDRAIL_DEFAULTS = {"upper": 0.90, "target": 0.80, "lower": 0.70}
_FITZPATRICK_THARP_DEFAULTS = {"upper": 1.0, "target": 0.80, "lower": 0.25}
_FITZPATRICK_THARP_RESETS = {"upperResetTarget": 0.80, "lowerResetTarget": 0.45}
_FITZPATRICK_THARP_MIN_CHANGE_PCT = 0.05
_GUARDRAIL_BALANCE_PROBES = 6
# Cost guard (review of ccdd246, finding 2): one request runs several searches
# plus full-path confirmations, so paths are capped below the general engine
# limit (default 5,000 when omitted) and the estimated total simulated cells are
# bounded. A request over either limit is refused with a ``too_expensive`` 400.
_GUARDRAIL_MAX_PATHS = 5000
_GUARDRAIL_MAX_WORK_CELLS = 250_000_000
# Search evaluations per bisection (solver iterations plus bound probes), the
# ceiling-doubling probes per spend search, and the full-path runs per request.
_GUARDRAIL_EVALS_PER_SEARCH = 26
_GUARDRAIL_CEILING_PROBES = 12
_GUARDRAIL_FULL_RUNS = 7


def _parse_guardrail_preset(body: dict[str, Any]) -> str:
    raw = body.get("preset")
    if raw is None:
        return "classic"
    if not isinstance(raw, str) or raw not in _GUARDRAIL_PRESETS:
        raise PlanningInputError(f"preset must be one of {', '.join(_GUARDRAIL_PRESETS)}")
    return raw


def _parse_min_change_pct(body: dict[str, Any], *, preset: str) -> float:
    raw = body.get("minChangePct")
    if raw is None:
        return _FITZPATRICK_THARP_MIN_CHANGE_PCT if preset == "fitzpatrick_tharp" else 0.0
    val = _finite_number(raw, "minChangePct")
    if not 0.0 <= val <= 0.5:
        raise PlanningInputError("minChangePct must lie within [0, 0.5]")
    return val


def _guardrail_thresholds(body: dict[str, Any], *, preset: str = "classic") -> dict[str, float]:
    raw = body.get("thresholds")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise PlanningInputError("thresholds must be an object or null")
    defaults = _FITZPATRICK_THARP_DEFAULTS if preset == "fitzpatrick_tharp" else _GUARDRAIL_DEFAULTS
    unknown = sorted(set(raw) - set(defaults))
    if unknown:
        raise PlanningInputError(
            f"thresholds has unknown key(s): {', '.join(unknown)} (allowed: upper, target, lower)"
        )
    resolved: dict[str, float] = {}
    for key, default in defaults.items():
        value = raw.get(key, default)
        if value is None:
            value = default
        resolved[key] = _finite_number(value, f"thresholds.{key}")
    if preset == "fitzpatrick_tharp":
        if not 0.0 < resolved["lower"] < resolved["target"] < resolved["upper"] <= 1.0:
            raise PlanningInputError(
                "thresholds must satisfy 0 < lower < target < upper <= 1 for fitzpatrick_tharp"
            )
    elif not 0.0 < resolved["lower"] < resolved["target"] < resolved["upper"] < 1.0:
        raise PlanningInputError("thresholds must satisfy 0 < lower < target < upper < 1")
    return resolved


def _guardrail_zone(success: float, thresholds: dict[str, float]) -> str:
    if thresholds["upper"] >= 1.0:
        if success >= 1.0:
            return "above_upper"
    elif success > thresholds["upper"]:
        return "above_upper"
    if success < thresholds["lower"]:
        return "below_lower"
    return "within_band"


def _client_guardrail_status(zone: str, *, suppressed: bool) -> str:
    """Closed client-facing status enum — never emits ``FAILURE``."""
    if suppressed or zone == "within_band":
        return "on_track"
    if zone == "above_upper":
        return "raise_available"
    return "review_recommended"


def _spend_to_target(
    ctx: _MonteCarloContext, *, initial_balance: float, target: float
) -> dict[str, Any]:
    """Solve the annual spend that hits ``target`` from ``initial_balance``.

    The search ceiling starts at a 25% draw plus guaranteed income and doubles
    while that spend still meets ``target`` (review of ccdd246, finding 1), so a
    short horizon is not capped at an arbitrary draw. If the target is still met
    at the final ceiling, the answer is reported as ``boundHit`` and NOT feasible,
    never as a solved spend.
    """
    solve_paths = min(ctx.paths, _SOLVE_PATHS)

    def success_at(spend: float) -> float:
        return _mc_success(
            ctx,
            initial_balance=initial_balance,
            net_spend_by_year=_schedule_for(ctx, annual_spend=spend),
            paths=solve_paths,
        )

    income = _total_guaranteed_income(ctx.body)
    hi = max(initial_balance * 0.25 + income, 1.0)
    for _ in range(_GUARDRAIL_CEILING_PROBES):
        if success_at(hi) < target:
            break
        hi *= 2.0
    result = solve_monotone(
        evaluate=success_at,
        lo=0.0,
        hi=hi,
        target=target,
        direction="decreasing",
    )
    bound_hit = result.bound_hit
    confirm = _mc_success(
        ctx,
        initial_balance=initial_balance,
        net_spend_by_year=_schedule_for(ctx, annual_spend=result.solved_value),
    )
    spend = round(result.solved_value, 2)
    return {
        "feasible": result.feasible and not bound_hit,
        "boundHit": bound_hit,
        "annualSpend": spend,
        "annualChange": round(spend - ctx.annual_spend, 2),
        "achievedSuccess": round(confirm, 4),
    }


def _balance_at_threshold(ctx: _MonteCarloContext, *, threshold: float) -> dict[str, Any]:
    """Solve the starting portfolio value at which success equals ``threshold``."""
    solve_paths = min(ctx.paths, _SOLVE_PATHS)
    lo, hi = _default_solve_bounds("initial_savings", ctx)
    if threshold >= 1.0:
        for _ in range(_GUARDRAIL_BALANCE_PROBES):
            if (
                _mc_success(
                    ctx,
                    initial_balance=hi,
                    net_spend_by_year=ctx.net_spend,
                    paths=solve_paths,
                )
                >= threshold
            ):
                break
            hi *= 2.0
    result = solve_monotone(
        evaluate=lambda x: _mc_success(
            ctx, initial_balance=x, net_spend_by_year=ctx.net_spend, paths=solve_paths
        ),
        lo=lo,
        hi=hi,
        target=threshold,
        direction="increasing",
    )
    confirm = _mc_success(ctx, initial_balance=result.solved_value, net_spend_by_year=ctx.net_spend)
    return {
        "feasible": result.feasible,
        "boundHit": not result.feasible,
        "portfolioValue": round(result.solved_value, 2),
        "achievedSuccess": round(confirm, 4),
    }


def _evaluate_anti_whipsaw(
    *,
    zone: str,
    annual_spend: float,
    reset_spend: dict[str, Any] | None,
    min_change_pct: float,
) -> dict[str, Any]:
    """Suppress guardrail paycheck edits smaller than ``min_change_pct``."""
    if zone == "within_band" or reset_spend is None or not reset_spend.get("feasible"):
        return {
            "minChangePct": round(min_change_pct, 4),
            "suppressed": False,
            "rawAnnualChange": 0.0,
            "effectiveAnnualChange": 0.0,
            "effectiveAnnualSpend": round(annual_spend, 2),
        }
    raw_change = float(reset_spend["annualChange"])
    change_pct = abs(raw_change) / annual_spend if annual_spend > 0 else 0.0
    suppressed = min_change_pct > 0.0 and change_pct < min_change_pct
    if suppressed:
        return {
            "minChangePct": round(min_change_pct, 4),
            "suppressed": True,
            "rawAnnualChange": round(raw_change, 2),
            "effectiveAnnualChange": 0.0,
            "effectiveAnnualSpend": round(annual_spend, 2),
        }
    return {
        "minChangePct": round(min_change_pct, 4),
        "suppressed": False,
        "rawAnnualChange": round(raw_change, 2),
        "effectiveAnnualChange": round(raw_change, 2),
        "effectiveAnnualSpend": round(float(reset_spend["annualSpend"]), 2),
    }


def _risk_based_guardrails_tool(
    body: dict[str, Any], market: MarketDataProvider, regime_engine: RegimeEngine
) -> dict[str, Any]:
    """``risk_based_guardrails`` — probability-of-success guardrails for one plan.

    Parses ``{ preset?, spendingCurve?, minChangePct?, thresholds?: {upper, target, lower}, ...baseMonteCarloBody }``.
    Returns today's success and zone, the portfolio values at which success
    would reach the upper and lower thresholds (static spending), the annual
    spend that returns the plan to ``target`` today, and the spend that would
    return it to its reset target if the portfolio reached each trigger.
    Supports ``preset="fitzpatrick_tharp"`` (100%/80%/25% with asymmetric
    80%/45% resets and 5% anti-whipsaw) and ``spendingCurve="blanchett_smile"``.
    Numbers and enums only; an illustration for the advisor, not advice.
    """
    if body.get("guardrails") is not None:
        raise PlanningInputError(
            "risk_based_guardrails models static spending; omit the Guyton-Klinger "
            "'guardrails' rules (run monte_carlo_decumulation for those)"
        )
    preset = _parse_guardrail_preset(body)
    spending_curve = _parse_spending_curve(body)
    min_change_pct = _parse_min_change_pct(body, preset=preset)
    thresholds = _guardrail_thresholds(body, preset=preset)
    upper_reset_target = (
        _FITZPATRICK_THARP_RESETS["upperResetTarget"]
        if preset == "fitzpatrick_tharp"
        else thresholds["target"]
    )
    lower_reset_target = (
        _FITZPATRICK_THARP_RESETS["lowerResetTarget"]
        if preset == "fitzpatrick_tharp"
        else thresholds["target"]
    )
    cma_as_of = body.get("capitalMarketAssumptionsAsOf") or body.get("asOf")
    if cma_as_of is not None and not isinstance(cma_as_of, str):
        raise PlanningInputError("capitalMarketAssumptionsAsOf must be an ISO date string or null")
    if isinstance(cma_as_of, str):
        cma_as_of = _validate_iso_date(cma_as_of, "capitalMarketAssumptionsAsOf")

    extra_keys = {"thresholds", "preset", "minChangePct", "capitalMarketAssumptionsAsOf"}
    mc_body = {k: v for k, v in body.items() if k not in extra_keys}
    mc_body.setdefault("seed", _SOLVE_SEED)
    mc_body.setdefault("paths", _GUARDRAIL_MAX_PATHS)
    paths = mc_body["paths"]
    if isinstance(paths, int) and not isinstance(paths, bool) and paths > _GUARDRAIL_MAX_PATHS:
        raise PlanningInputError(
            f"too_expensive: risk_based_guardrails allows at most {_GUARDRAIL_MAX_PATHS} paths"
        )
    ctx = _prepare_monte_carlo(mc_body, market, regime_engine)
    searches = 5  # two trigger searches, three spend-to-target searches
    evals = searches * (_GUARDRAIL_EVALS_PER_SEARCH + _GUARDRAIL_CEILING_PROBES)
    work = (evals * min(ctx.paths, _SOLVE_PATHS) + _GUARDRAIL_FULL_RUNS * ctx.paths) * (
        ctx.years * len(ctx.weights)
    )
    if work > _GUARDRAIL_MAX_WORK_CELLS:
        raise PlanningInputError(
            "too_expensive: reduce paths, the horizon, or the number of asset classes "
            "for risk_based_guardrails"
        )

    current = _run_monte_carlo(
        ctx, initial_balance=ctx.initial_balance, net_spend_by_year=ctx.net_spend
    )
    success = round(float(current["successProbability"]), 4)
    zone = _guardrail_zone(success, thresholds)
    upper = _balance_at_threshold(ctx, threshold=thresholds["upper"])
    lower = _balance_at_threshold(ctx, threshold=thresholds["lower"])
    today = _spend_to_target(ctx, initial_balance=ctx.initial_balance, target=thresholds["target"])
    at_upper = _spend_to_target(
        ctx, initial_balance=upper["portfolioValue"], target=upper_reset_target
    )
    at_lower = _spend_to_target(
        ctx, initial_balance=lower["portfolioValue"], target=lower_reset_target
    )
    if zone == "above_upper":
        reset_today = (
            today
            if upper_reset_target == thresholds["target"]
            else _spend_to_target(
                ctx, initial_balance=ctx.initial_balance, target=upper_reset_target
            )
        )
    elif zone == "below_lower":
        reset_today = (
            today
            if lower_reset_target == thresholds["target"]
            else _spend_to_target(
                ctx, initial_balance=ctx.initial_balance, target=lower_reset_target
            )
        )
    else:
        reset_today = None

    anti_whipsaw = _evaluate_anti_whipsaw(
        zone=zone,
        annual_spend=ctx.annual_spend,
        reset_spend=reset_today,
        min_change_pct=min_change_pct,
    )
    status = _client_guardrail_status(zone, suppressed=bool(anti_whipsaw["suppressed"]))
    horizon_age = ctx.current_age + ctx.years
    preview = _spending_schedule_preview(
        current_age=ctx.current_age,
        retirement_age=ctx.retirement_age,
        years=ctx.years,
        annual_spend=ctx.annual_spend,
        spend_cola=ctx.spend_cola,
        curve=spending_curve,
    )

    applied: list[str] = []
    response: dict[str, Any] = {
        "method": "probability_of_success_guardrails",
        "basis": "static_spend_schedule_same_seed_engine",
        "preset": preset,
        "spendingCurve": spending_curve,
        "status": status,
        "thresholds": {k: round(v, 4) for k, v in thresholds.items()},
        "resetTargets": {
            "upperResetTarget": round(upper_reset_target, 4),
            "lowerResetTarget": round(lower_reset_target, 4),
        },
        "antiWhipsaw": anti_whipsaw,
        "portfolioValue": round(ctx.initial_balance, 2),
        "annualSpend": round(ctx.annual_spend, 2),
        "currentSuccess": success,
        "currentSuccessConfidenceInterval": current["successProbabilityConfidenceInterval"],
        "zone": zone,
        "triggers": {
            "upper": {**upper, "spendingAtTarget": at_upper},
            "lower": {**lower, "spendingAtTarget": at_lower},
        },
        "spendingAdjustment": {"targetSuccess": round(thresholds["target"], 4), **today},
        "spendingSchedulePreview": preview,
        "horizonAge": horizon_age,
        "capitalMarketAssumptionsAsOf": cma_as_of,
        "pathsSearch": min(ctx.paths, _SOLVE_PATHS),
        "pathsConfirm": ctx.paths,
        "seedUsed": ctx.seed,
    }
    # Inputs that shape every figure are named and echoed (review of ccdd246,
    # finding 4), the same blocks monte_carlo_decumulation returns.
    if ctx.ltc_shock is not None:
        applied.append("ltc_shock")
        baseline = _run_monte_carlo(
            ctx,
            initial_balance=ctx.initial_balance,
            net_spend_by_year=ctx.net_spend_without_ltc_shock,
        )
        baseline_probability = float(baseline["successProbability"])
        response["ltcShock"] = ltc_shock_summary(
            ctx.ltc_shock, current_age=ctx.current_age, years=ctx.years
        )
        response["ltcShockImpact"] = {
            "basis": "same_seed_same_returns_with_vs_without_ltc_shock",
            "baselineSuccessProbability": round(baseline_probability, 4),
            "withShockSuccessProbability": success,
            "successProbabilityDelta": round(success - baseline_probability, 4),
        }
    if ctx.goal_funding_schedule:
        applied.append("goal_funding")
        response["goalFundingPolicy"] = {
            "mode": "priority_then_earlier_year_then_input_order",
            "basis": "path_level_priority_funding_after_base_spend_before_growth",
        }
        response["goalFundingSchedule"] = ctx.goal_funding_schedule
        response["goalFunding"] = current.get("goalFunding")
    if applied:
        response["basis"] = "static_spend_schedule_same_seed_engine_with_" + "_and_".join(applied)
    response["inputsApplied"] = applied
    return response


def _opt_num(body: dict[str, Any], key: str, default: float) -> float:
    if key not in body or body[key] is None:
        return default
    value = body[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanningInputError(f"field '{key}' must be a number")
    return float(value)


def _resolve_engine_filing_status(raw: Any) -> FilingStatus:
    """Accept the contract codes (single/mfj/mfs) or the engine's own statuses."""
    if not isinstance(raw, str):
        raise PlanningInputError("filing_status is required: single, mfj or mfs")
    if raw in ("single", "mfj", "mfs"):
        return engine_filing_status(cast("Any", raw))
    if raw in ("married_joint", "married_separate", "head_of_household"):
        return cast(FilingStatus, raw)
    raise PlanningInputError("filing_status must be one of single/mfj/mfs")


def irmaa_headroom_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``irmaa_headroom`` — room before the next projected Medicare IRMAA cliff."""
    try:
        raw_table = body.get("irmaa_table")
        if raw_table is not None:
            table = IrmaaTable.from_dict(raw_table)
        else:
            fs = _resolve_engine_filing_status(body.get("filing_status"))
            # Omitted, the tiers published for the target premium year are used
            # (the newest registered tiers when that year is not yet published).
            source_year = body.get("source_year", _as_int(body, "target_premium_year"))
            if isinstance(source_year, bool) or not isinstance(source_year, int):
                raise PlanningInputError("source_year must be an integer")
            table = reference_irmaa_table(fs, source_year=source_year)
        result = irmaa_headroom(
            table=table,
            target_premium_year=_as_int(body, "target_premium_year"),
            magi_ex_conversion=_as_number(body, "magi_ex_conversion"),
            per_person=_as_int(body, "per_person"),
            inflation=_as_number(body, "inflation"),
            buffer=_as_number(body, "buffer"),
        )
    except TableError as exc:
        raise PlanningInputError(str(exc)) from exc
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc
    payload = asdict(result)
    payload["irmaaTableVersion"] = table.table_version
    payload["irmaaTableSource"] = table.source
    payload["irmaaTableLastVerified"] = table.last_verified
    return payload


def _parse_contract(body: dict[str, Any]) -> PlanningContract:
    raw = body.get("contract")
    if not isinstance(raw, dict):
        raise PlanningInputError("'contract' (a PlanningContract object) is required")
    try:
        return PlanningContract.from_dict(raw)
    except PlanningContractError as exc:
        raise PlanningInputError(str(exc)) from exc


def _resolve_tables(
    body: dict[str, Any], contract: PlanningContract
) -> tuple[BracketTable, IrmaaTable, StateConversionRule | None, str, str, str]:
    """Use caller-injected tables when present, else the engine reference set."""
    try:
        if body.get("bracket_table") is not None:
            bt, bt_src = BracketTable.from_dict(body["bracket_table"]), "caller_provided"
        else:
            bt, bt_src = reference_bracket_table(contract.tax_year), "engine_reference"
        if body.get("irmaa_table") is not None:
            it, it_src = IrmaaTable.from_dict(body["irmaa_table"]), "caller_provided"
        else:
            # The tiers for the first conversion's premium year (or the newest
            # before it); later premium years project those tiers forward.
            it = reference_irmaa_table(
                contract.engine_filing_status,
                source_year=irmaa_premium_year(contract.tax_year),
            )
            it_src = "engine_reference"
        if body.get("state_rule") is not None:
            sr: StateConversionRule | None = StateConversionRule.from_dict(body["state_rule"])
            sr_src = "caller_provided"
        else:
            sr, sr_src = reference_state_rule(contract.state_code), "engine_reference"
    except TableError as exc:
        raise PlanningInputError(str(exc)) from exc
    return bt, it, sr, bt_src, it_src, sr_src


def _resolve_aca(body: dict[str, Any]) -> AcaSituation | None:
    """Parse an optional injected ACA situation; ``None`` ⇒ ACA cliff stays a note."""
    raw = body.get("aca")
    if raw is None:
        return None
    try:
        return AcaSituation.from_dict(raw)
    except (TableError, KeyError, TypeError, ValueError) as exc:
        raise PlanningInputError(f"invalid 'aca': {exc}") from exc


def analyze_roth_conversion_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``analyze_roth_conversion`` — composite multi-year Roth/IRMAA analysis."""
    contract = _parse_contract(body)
    bt, it, sr, bt_src, it_src, sr_src = _resolve_tables(body, contract)
    result = analyze_roth_conversion(
        contract,
        irmaa_table=it,
        bracket_table=bt,
        state_rule=sr,
        aca=_resolve_aca(body),
        irmaa_inflation=_opt_num(body, "irmaa_inflation", 0.03),
        irmaa_buffer=_opt_num(body, "irmaa_buffer", 5_000.0),
        growth_rate=_opt_num(body, "growth_rate", 0.05),
        bracket_table_source=bt_src,
        irmaa_table_source=it_src,
        state_rule_source=sr_src,
    )
    return asdict(result)


def sequence_conversions_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``sequence_conversions`` — the multi-year split roll-up only."""
    contract = _parse_contract(body)
    bt, it, sr, bt_src, it_src, sr_src = _resolve_tables(body, contract)
    result = sequence_conversions(
        contract,
        irmaa_table=it,
        bracket_table=bt,
        state_rule=sr,
        aca=_resolve_aca(body),
        irmaa_inflation=_opt_num(body, "irmaa_inflation", 0.03),
        irmaa_buffer=_opt_num(body, "irmaa_buffer", 5_000.0),
        growth_rate=_opt_num(body, "growth_rate", 0.05),
    )
    payload = asdict(result)
    payload["bracketTableYear"] = bt.year
    payload["bracketTableSource"] = bt_src
    payload["bracketTableVersion"] = bt.table_version
    payload["bracketTableReferenceSource"] = bt.source
    payload["bracketTableLastVerified"] = bt.last_verified
    payload["irmaaTiersSourceYear"] = it.source_year
    payload["irmaaTableSource"] = it_src
    payload["irmaaTableVersion"] = it.table_version
    payload["irmaaTableReferenceSource"] = it.source
    payload["irmaaTableLastVerified"] = it.last_verified
    payload["stateRuleSource"] = "none" if sr is None else sr_src
    payload["stateRuleTableVersion"] = None if sr is None else sr.table_version
    payload["stateRuleReferenceSource"] = None if sr is None else sr.source
    payload["stateRuleLastVerified"] = None if sr is None else sr.last_verified
    return payload


def tax_location_scorecard_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``tax_location_scorecard`` — Dammon-Spatt-Zhang placement diagnostic."""
    holdings = body.get("holdings")
    if not isinstance(holdings, list):
        raise PlanningInputError("holdings must be a non-empty list")
    try:
        return tax_location_scorecard(holdings=holdings)
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def tax_aware_trim_preview_tool(body: dict[str, Any]) -> dict[str, Any]:
    """``tax_aware_trim_preview`` — read-only LTFO / IRA-first trim proposal."""
    lots = body.get("lots")
    if not isinstance(lots, list):
        raise PlanningInputError("lots must be a non-empty list")
    st_rate = body.get("shortTermTaxRate", 0.37)
    lt_rate = body.get("longTermTaxRate", 0.20)
    if isinstance(st_rate, bool) or not isinstance(st_rate, (int, float)):
        raise PlanningInputError("shortTermTaxRate must be a number or omitted")
    if isinstance(lt_rate, bool) or not isinstance(lt_rate, (int, float)):
        raise PlanningInputError("longTermTaxRate must be a number or omitted")
    try:
        return tax_aware_trim_preview(
            target_raise_usd=_as_number(body, "targetRaiseUsd"),
            lots=lots,
            short_term_tax_rate=float(st_rate),
            long_term_tax_rate=float(lt_rate),
        )
    except ValueError as exc:
        raise PlanningInputError(str(exc)) from exc


def build_tool_handlers(
    *, market: MarketDataProvider, regime_engine: RegimeEngine
) -> dict[str, ToolHandler]:
    """Construct the planning tool registry with its data dependencies injected.

    Tool ids MUST match the planning wire contract exactly.
    """

    def correlation_matrix_tool(body: dict[str, Any]) -> dict[str, Any]:
        return _correlation_matrix_tool(body, market)

    def capital_market_assumptions_tool(body: dict[str, Any]) -> dict[str, Any]:
        return _capital_market_assumptions_tool(body, market)

    def historical_blend_tool(body: dict[str, Any]) -> dict[str, Any]:
        return _historical_blend_tool(body, market)

    def regime_return_generator_tool(body: dict[str, Any]) -> dict[str, Any]:
        return _regime_return_generator_tool(body, regime_engine)

    def monte_carlo_decumulation_tool(body: dict[str, Any]) -> dict[str, Any]:
        return _monte_carlo_decumulation_tool(body, market, regime_engine)

    def solve_goal_tool(body: dict[str, Any]) -> dict[str, Any]:
        return _solve_goal_tool(body, market, regime_engine)

    def risk_based_guardrails_tool(body: dict[str, Any]) -> dict[str, Any]:
        return _risk_based_guardrails_tool(body, market, regime_engine)

    def regime_conditioned_swr_tool(body: dict[str, Any]) -> dict[str, Any]:
        return _regime_conditioned_swr_tool(body, regime_engine)

    def portfolio_xray_tool(body: dict[str, Any]) -> dict[str, Any]:
        return _portfolio_xray_tool(body, regime_engine)

    def optimize_allocation_tool(body: dict[str, Any]) -> dict[str, Any]:
        return _optimize_allocation_tool(body, market, regime_engine)

    def build_planning_report_tool(body: dict[str, Any]) -> dict[str, Any]:
        return _build_planning_report_tool(body, regime_engine)

    return {
        "monte_carlo_decumulation": monte_carlo_decumulation_tool,
        "solve_goal": solve_goal_tool,
        "risk_based_guardrails": risk_based_guardrails_tool,
        "analyze_goals": analyze_goals_tool,
        "project_cash_flow": project_cash_flow_tool,
        "cashflow_planning_bridge": cashflow_planning_bridge_tool,
        "household_alm_snapshot": household_alm_snapshot_tool,
        "cash_reserve_analysis": cash_reserve_analysis_tool,
        "budget_pacing_projection": budget_pacing_projection_tool,
        "education_funding": education_funding_tool,
        "education_vehicle_rules": education_vehicle_rules_tool,
        "income_layering": income_layering_tool,
        "glide_path": glide_path_tool,
        "tax_aware_withdrawal": tax_aware_withdrawal_tool,
        "correlation_matrix": correlation_matrix_tool,
        "capital_market_assumptions": capital_market_assumptions_tool,
        "historical_blend": historical_blend_tool,
        "regime_return_generator": regime_return_generator_tool,
        "roth_conversion": roth_conversion_tool,
        "sequence_of_returns_stress": sequence_of_returns_stress_tool,
        "rmd": rmd_tool,
        "tax_bracket_headroom": tax_bracket_headroom_tool,
        "inherited_ira_analysis": inherited_ira_analysis_tool,
        "household_social_security_benefits": household_social_security_benefits_tool,
        "social_security_claiming": social_security_claiming_tool,
        "regime_conditioned_swr": regime_conditioned_swr_tool,
        "portfolio_xray": portfolio_xray_tool,
        "optimize_allocation": optimize_allocation_tool,
        "risk_profile_score": risk_profile_score_tool,
        "fire": fire_tool,
        "risk_metrics": risk_metrics_tool,
        "performance_analysis": performance_analysis_tool,
        "rebalance": rebalance_tool,
        "tax_location_scorecard": tax_location_scorecard_tool,
        "tax_aware_trim_preview": tax_aware_trim_preview_tool,
        "irmaa_headroom": irmaa_headroom_tool,
        "analyze_roth_conversion": analyze_roth_conversion_tool,
        "sequence_conversions": sequence_conversions_tool,
        "build_planning_report": build_planning_report_tool,
    }


__all__ = [
    "ToolHandler",
    "analyze_goals_tool",
    "analyze_roth_conversion_tool",
    "budget_pacing_projection_tool",
    "build_tool_handlers",
    "cash_reserve_analysis_tool",
    "cashflow_planning_bridge_tool",
    "education_funding_tool",
    "education_vehicle_rules_tool",
    "income_layering_tool",
    "inherited_ira_analysis_tool",
    "fire_tool",
    "glide_path_tool",
    "irmaa_headroom_tool",
    "project_cash_flow_tool",
    "sequence_conversions_tool",
    "performance_analysis_tool",
    "rebalance_tool",
    "risk_metrics_tool",
    "risk_profile_score_tool",
    "rmd_tool",
    "roth_conversion_tool",
    "sequence_of_returns_stress_tool",
    "household_alm_snapshot_tool",
    "household_social_security_benefits_tool",
    "social_security_claiming_tool",
    "tax_aware_trim_preview_tool",
    "tax_aware_withdrawal_tool",
    "tax_bracket_headroom_tool",
    "tax_location_scorecard_tool",
]
