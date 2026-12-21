# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Specification-level property-based tests (Hypothesis) for Slice 2/3 financial math.

Covers:
  - Fitzpatrick-Tharp probability guardrails (100/80/25 + 5% anti-whipsaw filter,
    threshold bounds, deterministic replay metadata, zero/negative balance handling)
  - Blanchett (2014) Retirement Spending Smile monotonicity and bounds
  - Dammon-Spatt-Zhang (2004) tax-location scorecard conservation and read-only guarantees
  - LTFO + IRA/Roth-first tax-aware trim preview lot-sum conservation, bucket order,
    missing-basis null propagation, and strict read-only guarantees
"""

from __future__ import annotations

import copy
import itertools
import math
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nexus_core.app.planning.contract import PlanningInfeasibleError
from nexus_core.app.planning.tools import (
    PlanningInputError,
    _client_guardrail_status,
    _evaluate_anti_whipsaw,
    _guardrail_thresholds,
    _guardrail_zone,
    _risk_based_guardrails_tool,
    _spending_curve_multiplier,
    _spending_schedule_preview,
)
from nexus_core.data.providers import MarketDataProvider
from nexus_core.engine.planning.rebalance import tax_aware_trim_preview
from nexus_core.engine.planning.tax_location import tax_location_scorecard
from nexus_core.engine.regime import RegimeEngine

_HYP_SETTINGS = settings(max_examples=80, deadline=None, derandomize=True)

_BUCKETS = ("taxable", "traditional", "roth", "unknown")
_EFFICIENCIES = (
    "tax_inefficient_yield",
    "high_growth_equity",
    "tax_efficient_equity",
    "cash_like",
    "unclassified",
)
_HOLDING_PERIODS = ("short_term", "long_term", "unknown")
_BUCKET_ORDER = {"traditional": 0, "roth": 1, "taxable": 2, "unknown": 3}


# ── Fitzpatrick-Tharp guardrails & anti-whipsaw ──────────────────────────────


@_HYP_SETTINGS
@given(
    lower=st.floats(min_value=-0.5, max_value=1.5, allow_nan=False, allow_infinity=False),
    target=st.floats(min_value=-0.5, max_value=1.5, allow_nan=False, allow_infinity=False),
    upper=st.floats(min_value=-0.5, max_value=1.5, allow_nan=False, allow_infinity=False),
)
def test_fitzpatrick_tharp_threshold_bounds_and_zone_monotonicity(
    lower: float, target: float, upper: float
) -> None:
    body = {"thresholds": {"lower": lower, "target": target, "upper": upper}}
    valid = 0.0 < lower < target < upper <= 1.0
    if not valid:
        with pytest.raises(PlanningInputError):
            _guardrail_thresholds(body, preset="fitzpatrick_tharp")
        return

    resolved = _guardrail_thresholds(body, preset="fitzpatrick_tharp")
    assert resolved == {"lower": lower, "target": target, "upper": upper}

    # Zone classification is monotone across success probability in [0, 1].
    rank = {"below_lower": 0, "within_band": 1, "above_upper": 2}
    grid = [i / 20.0 for i in range(21)]
    zones = [_guardrail_zone(p, resolved) for p in grid]
    for prev, curr in itertools.pairwise(zones):
        assert rank[curr] >= rank[prev]


@_HYP_SETTINGS
@given(
    annual_spend=st.floats(
        min_value=1.0, max_value=5_000_000.0, allow_nan=False, allow_infinity=False
    ),
    pct_delta=st.floats(min_value=-0.4, max_value=0.4, allow_nan=False, allow_infinity=False),
    zone=st.sampled_from(["below_lower", "within_band", "above_upper"]),
)
def test_fitzpatrick_tharp_anti_whipsaw_5pct_filter(
    annual_spend: float, pct_delta: float, zone: str
) -> None:
    annual_change = annual_spend * pct_delta
    reset_spend = {
        "feasible": True,
        "annualSpend": annual_spend + annual_change,
        "annualChange": annual_change,
    }
    res = _evaluate_anti_whipsaw(
        zone=zone,
        annual_spend=annual_spend,
        reset_spend=reset_spend,
        min_change_pct=0.05,
    )
    if zone == "within_band":
        assert res["suppressed"] is False
        assert res["effectiveAnnualChange"] == 0.0
        assert _client_guardrail_status(zone, suppressed=False) == "on_track"
    elif abs(annual_change) / annual_spend < 0.05 - 1e-12:
        assert res["suppressed"] is True
        assert res["effectiveAnnualChange"] == 0.0
        assert res["effectiveAnnualSpend"] == round(annual_spend, 2)
        assert _client_guardrail_status(zone, suppressed=True) == "on_track"
    elif abs(annual_change) / annual_spend > 0.05 + 1e-12:
        assert res["suppressed"] is False
        assert res["effectiveAnnualChange"] == round(annual_change, 2)
        expected_status = "raise_available" if zone == "above_upper" else "review_recommended"
        assert _client_guardrail_status(zone, suppressed=False) == expected_status
    assert "FAILURE" not in _client_guardrail_status(zone, suppressed=bool(res["suppressed"]))


def _guardrail_body(balance: float, annual_spend: float) -> dict[str, Any]:
    return {
        "contractVersion": "0.1.0",
        "preset": "fitzpatrick_tharp",
        "spendingCurve": "blanchett_smile",
        "currentAge": 68,
        "retirementAge": 68,
        "horizonAge": 80,
        "accounts": [
            {
                "type": "taxable",
                "balance": balance,
                "allocation": {"us_equity": 0.6, "us_bonds": 0.4},
            }
        ],
        "assetClasses": [
            {"id": "us_equity", "expectedReturn": 0.07, "volatility": 0.16, "lambda": 0.35},
            {"id": "us_bonds", "expectedReturn": 0.03, "volatility": 0.05, "lambda": 0.10},
        ],
        "correlations": {"us_equity": {"us_bonds": 0.1}, "us_bonds": {"us_equity": 0.1}},
        "annualSpend": annual_spend,
        "spendColaRate": 0.02,
        "guaranteedIncome": [],
        "returnModel": "multivariate_normal",
        "paths": 60,
    }


@settings(max_examples=4, deadline=None, derandomize=True)
@given(
    balance=st.floats(
        min_value=-500_000.0, max_value=5_000_000.0, allow_nan=False, allow_infinity=False
    ),
    annual_spend=st.floats(
        min_value=10_000.0, max_value=250_000.0, allow_nan=False, allow_infinity=False
    ),
)
def test_fitzpatrick_tharp_deterministic_replay_and_nonpositive_balance(
    balance: float, annual_spend: float
) -> None:
    body = _guardrail_body(balance, annual_spend)
    market = object.__new__(MarketDataProvider)
    engine = RegimeEngine()

    if balance <= 0.0:
        with pytest.raises((PlanningInputError, PlanningInfeasibleError)):
            _risk_based_guardrails_tool(body, market, engine)
        return

    out1 = _risk_based_guardrails_tool(body, market, engine)
    out2 = _risk_based_guardrails_tool(body, market, engine)
    assert out1 == out2
    assert out1["thresholds"] == {"upper": 1.0, "target": 0.8, "lower": 0.25}
    assert out1["antiWhipsaw"]["minChangePct"] == 0.05
    assert isinstance(out1["seedUsed"], int)
    assert 0.0 <= out1["currentSuccess"] <= 1.0
    assert out1["status"] in {"on_track", "raise_available", "review_recommended"}
    assert (
        out1["triggers"]["upper"]["portfolioValue"] >= out1["triggers"]["lower"]["portfolioValue"]
    )


# ── Blanchett (2014) Retirement Spending Smile ───────────────────────────────


@_HYP_SETTINGS
@given(
    retirement_age=st.integers(min_value=45, max_value=80),
    offset=st.integers(min_value=-10, max_value=45),
)
def test_blanchett_spending_smile_bounds_and_shape(retirement_age: int, offset: int) -> None:
    age = retirement_age + offset
    flat = _spending_curve_multiplier(age, retirement_age, "flat")
    assert flat == 1.0

    mult = _spending_curve_multiplier(age, retirement_age, "blanchett_smile")
    assert math.isfinite(mult)
    if offset <= 0:
        assert mult == 1.0
    elif offset <= 15:
        assert 0.87 - 1e-6 <= mult <= 1.0 + 1e-6
        prev = _spending_curve_multiplier(age - 1, retirement_age, "blanchett_smile")
        assert mult <= prev + 1e-6
    elif offset <= 30:
        assert 0.87 - 1e-6 <= mult <= 0.95 + 1e-6
        prev = _spending_curve_multiplier(age - 1, retirement_age, "blanchett_smile")
        assert mult >= prev - 1e-6
    else:
        assert abs(mult - 0.95) <= 1e-6


@_HYP_SETTINGS
@given(
    current_age=st.integers(min_value=50, max_value=75),
    retirement_delay=st.integers(min_value=0, max_value=10),
    years=st.integers(min_value=1, max_value=40),
    annual_spend=st.floats(
        min_value=1_000.0, max_value=500_000.0, allow_nan=False, allow_infinity=False
    ),
)
def test_spending_schedule_preview_finite_and_nonnegative(
    current_age: int, retirement_delay: int, years: int, annual_spend: float
) -> None:
    retirement_age = current_age + retirement_delay
    rows = _spending_schedule_preview(
        current_age=current_age,
        retirement_age=retirement_age,
        years=years,
        annual_spend=annual_spend,
        spend_cola=0.025,
        curve="blanchett_smile",
    )
    expected_len = max(0, years - retirement_delay)
    assert len(rows) == expected_len
    for row in rows:
        assert row["age"] >= retirement_age
        assert math.isfinite(row["realMultiplier"]) and 0.87 - 1e-6 <= row["realMultiplier"] <= 1.0
        assert math.isfinite(row["nominalSpend"]) and row["nominalSpend"] >= 0.0


# ── Dammon-Spatt-Zhang tax-location scorecard ────────────────────────────────


_holding_strategy = st.fixed_dictionaries(
    {
        "valueUsd": st.floats(
            min_value=0.0, max_value=5_000_000.0, allow_nan=False, allow_infinity=False
        ),
        "taxBucket": st.sampled_from(_BUCKETS),
        "efficiencyClass": st.sampled_from(_EFFICIENCIES),
    }
)


@_HYP_SETTINGS
@given(raw_holdings=st.lists(_holding_strategy, min_size=1, max_size=12))
def test_tax_location_scorecard_conservation_and_read_only(
    raw_holdings: list[dict[str, Any]],
) -> None:
    holdings = [{**row, "id": f"h-{idx}"} for idx, row in enumerate(raw_holdings)]
    total_input = sum(h["valueUsd"] for h in holdings)
    snapshot = copy.deepcopy(holdings)

    if total_input <= 0.0:
        with pytest.raises(ValueError):
            tax_location_scorecard(holdings=holdings)
        return

    res = tax_location_scorecard(holdings=holdings)
    assert holdings == snapshot
    assert res["methodology"] == "dammon_spatt_zhang_2004"
    assert res["readOnly"] is True

    total = res["totalValueUsd"]
    classified = res["classifiedValueUsd"]
    unknown = res["unclassifiedOrUnknownValueUsd"]
    misplaced = res["misplacedValueUsd"]

    tol = 0.02 * len(holdings)
    assert abs(sum(res["bucketTotalsUsd"].values()) - total) <= tol
    assert abs(sum(res["efficiencyTotalsUsd"].values()) - total) <= tol
    assert abs((classified + unknown) - total) <= tol
    assert 0.0 <= misplaced <= classified + tol
    assert abs(sum(res["bucketWeights"].values()) - 1.0) <= 0.002

    classified_raw = sum(
        h["valueUsd"]
        for h in holdings
        if h["taxBucket"] != "unknown" and h["efficiencyClass"] != "unclassified"
    )
    if classified_raw == 0.0:
        assert res["score"] is None
    else:
        assert res["score"] is not None
        assert 0.0 <= res["score"] <= 100.0

    for m in res["mismatches"]:
        assert m["preferredBucket"] in {"traditional", "roth", "taxable"}
        assert m["valueUsd"] >= 0.0


# ── LTFO + IRA/Roth-first trim preview ───────────────────────────────────────


_lot_strategy = st.fixed_dictionaries(
    {
        "symbol": st.sampled_from(["VTI", "BND", "QQQ", "AAPL", "CASH"]),
        "taxBucket": st.sampled_from(_BUCKETS),
        "holdingPeriod": st.sampled_from(_HOLDING_PERIODS),
        "marketValueUsd": st.floats(
            min_value=1.0, max_value=500_000.0, allow_nan=False, allow_infinity=False
        ),
        "costBasisUsd": st.one_of(
            st.none(),
            st.floats(min_value=0.0, max_value=600_000.0, allow_nan=False, allow_infinity=False),
        ),
        "recentPurchaseWithin30Days": st.booleans(),
    }
)


@_HYP_SETTINGS
@given(
    target_raise_usd=st.floats(
        min_value=-10_000.0, max_value=2_000_000.0, allow_nan=False, allow_infinity=False
    ),
    raw_lots=st.lists(_lot_strategy, min_size=1, max_size=10),
)
def test_tax_aware_trim_preview_conservation_order_and_nulls(
    target_raise_usd: float, raw_lots: list[dict[str, Any]]
) -> None:
    lots = [{**row, "lotId": f"lot-{idx}"} for idx, row in enumerate(raw_lots)]
    snapshot = copy.deepcopy(lots)

    if target_raise_usd <= 0.0:
        with pytest.raises(ValueError):
            tax_aware_trim_preview(target_raise_usd=target_raise_usd, lots=lots)
        return

    res = tax_aware_trim_preview(target_raise_usd=target_raise_usd, lots=lots)
    assert lots == snapshot
    assert res["readOnlyProposal"] is True
    assert res["executesOrders"] is False

    tol = 0.02 * (len(lots) + 1)
    mv_by_id = {lot["lotId"]: lot["marketValueUsd"] for lot in lots}
    seen_ids: set[str] = set()
    prev_rank = -1
    trim_sum = 0.0
    any_missing_taxable_basis = False

    for t in res["proposedTrims"]:
        assert t["lotId"] not in seen_ids
        seen_ids.add(t["lotId"])
        assert 0.0 <= t["trimAmountUsd"] <= mv_by_id[t["lotId"]] + 0.01
        trim_sum += t["trimAmountUsd"]

        rank = _BUCKET_ORDER[t["taxBucket"]]
        assert rank >= prev_rank
        prev_rank = rank

        if t["missingCostBasis"]:
            any_missing_taxable_basis = True
            assert t["taxBucket"] == "taxable"
            assert t["costBasisUsd"] is None
            assert t["estimatedTaxUsd"] is None

    assert abs(trim_sum - res["proposedRaiseUsd"]) <= tol
    assert abs((res["proposedRaiseUsd"] + res["shortfallUsd"]) - res["targetRaiseUsd"]) <= tol
    assert res["hasMissingCostBasis"] is any_missing_taxable_basis
    if any_missing_taxable_basis:
        assert res["estimatedTaxUsd"] is None
