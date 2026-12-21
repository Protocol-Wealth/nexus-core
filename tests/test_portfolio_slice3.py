# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Unit tests for Slice 3 portfolio analytics additions."""

from __future__ import annotations

import pytest

from nexus_core.engine.planning.rebalance import tax_aware_trim_preview
from nexus_core.engine.planning.risk_metrics import risk_metrics
from nexus_core.engine.planning.tax_location import tax_location_scorecard


def test_risk_metrics_tracks_max_drawdown_recovery() -> None:
    res = risk_metrics(returns=[0.10, -0.20, -0.10, 0.25, 0.20])
    assert res["maxDrawdown"] < 0
    assert res["maxDrawdownPeakIndex"] == 0
    assert res["maxDrawdownTroughIndex"] == 2
    assert res["maxDrawdownRecovered"] is True
    assert res["maxDrawdownRecoveryPeriods"] == 2

    unrecovered = risk_metrics(returns=[0.10, -0.25, -0.05, 0.02])
    assert unrecovered["maxDrawdownRecovered"] is False
    assert unrecovered["maxDrawdownRecoveryPeriods"] is None

    flat = risk_metrics(returns=[0.02, 0.03, 0.01])
    assert flat["maxDrawdown"] == 0.0
    assert flat["maxDrawdownRecovered"] is True
    assert flat["maxDrawdownRecoveryPeriods"] == 0


def test_tax_location_scorecard_flags_misplaced_and_keeps_unknown_explicit() -> None:
    res = tax_location_scorecard(
        holdings=[
            {
                "id": "bond_fund",
                "valueUsd": 100_000,
                "taxBucket": "taxable",
                "efficiencyClass": "tax_inefficient_yield",
            },
            {
                "id": "growth_fund",
                "valueUsd": 200_000,
                "taxBucket": "traditional",
                "efficiencyClass": "high_growth_equity",
            },
            {
                "id": "roth_growth",
                "valueUsd": 50_000,
                "taxBucket": "roth",
                "efficiencyClass": "high_growth_equity",
            },
            {
                "id": "entity_trust",
                "valueUsd": 150_000,
                "taxBucket": "unknown",
                "efficiencyClass": "unclassified",
            },
        ]
    )
    assert res["methodology"] == "dammon_spatt_zhang_2004"
    assert res["readOnly"] is True
    assert res["totalValueUsd"] == 500_000.0
    assert res["unclassifiedOrUnknownValueUsd"] == 150_000.0
    assert res["misplacedValueUsd"] == 300_000.0
    assert res["score"] == pytest.approx(14.3, abs=0.1)
    assert len(res["mismatches"]) == 2
    by_id = {m["id"]: m for m in res["mismatches"]}
    assert by_id["bond_fund"]["preferredBucket"] == "traditional"
    assert by_id["growth_fund"]["preferredBucket"] == "roth"


def test_tax_aware_trim_preview_orders_ira_first_then_ltfo_and_flags_missing_basis() -> None:
    res = tax_aware_trim_preview(
        target_raise_usd=85_000,
        lots=[
            {
                "lotId": "tax_high_gain",
                "symbol": "AAPL",
                "taxBucket": "taxable",
                "holdingPeriod": "short_term",
                "marketValueUsd": 40_000,
                "costBasisUsd": 10_000,
            },
            {
                "lotId": "tax_loss",
                "symbol": "VTI",
                "taxBucket": "taxable",
                "holdingPeriod": "long_term",
                "marketValueUsd": 30_000,
                "costBasisUsd": 35_000,
                "recentPurchaseWithin30Days": True,
            },
            {
                "lotId": "trad_lot",
                "symbol": "BND",
                "taxBucket": "traditional",
                "marketValueUsd": 25_000,
            },
            {
                "lotId": "roth_lot",
                "symbol": "QQQ",
                "taxBucket": "roth",
                "marketValueUsd": 20_000,
            },
            {
                "lotId": "tax_missing_basis",
                "symbol": "MSFT",
                "taxBucket": "taxable",
                "holdingPeriod": "long_term",
                "marketValueUsd": 25_000,
                "costBasisUsd": None,
            },
        ],
    )
    assert res["readOnlyProposal"] is True
    assert res["executesOrders"] is False
    assert res["proposedRaiseUsd"] == 85_000.0
    assert res["shortfallUsd"] == 0.0
    order = [t["lotId"] for t in res["proposedTrims"]]
    assert order == ["trad_lot", "roth_lot", "tax_high_gain"]

    # Missing basis must NEVER be assumed $0.
    missing = tax_aware_trim_preview(
        target_raise_usd=10_000,
        lots=[
            {
                "lotId": "nobasis",
                "symbol": "NVDA",
                "taxBucket": "taxable",
                "holdingPeriod": "long_term",
                "marketValueUsd": 20_000,
                "costBasisUsd": None,
            }
        ],
    )
    assert missing["hasMissingCostBasis"] is True
    assert missing["estimatedTaxUsd"] is None
    assert missing["proposedTrims"][0]["missingCostBasis"] is True
    assert missing["proposedTrims"][0]["estimatedTaxUsd"] is None

    # Loss lot without wash-sale sorts ahead of loss lot inside 30-day window.
    wash = tax_aware_trim_preview(
        target_raise_usd=20_000,
        lots=[
            {
                "lotId": "loss_wash",
                "symbol": "SPY",
                "taxBucket": "taxable",
                "holdingPeriod": "long_term",
                "marketValueUsd": 20_000,
                "costBasisUsd": 26_000,
                "recentPurchaseWithin30Days": True,
            },
            {
                "lotId": "loss_clean",
                "symbol": "VOO",
                "taxBucket": "taxable",
                "holdingPeriod": "long_term",
                "marketValueUsd": 20_000,
                "costBasisUsd": 25_000,
                "recentPurchaseWithin30Days": False,
            },
        ],
    )
    assert wash["proposedTrims"][0]["lotId"] == "loss_clean"
    assert wash["washSaleFlaggedCount"] == 0
