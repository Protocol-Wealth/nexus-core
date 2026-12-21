# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Rebalance-to-target drift + trade list (educational).

Given current holdings (value per asset id) and a set of target weights, report
the per-asset drift from target and the self-financing trades (buys positive,
sells negative) that restore the target allocation, plus the one-way turnover.

Pure and deterministic — plain numbers in, plain data out; no market data, no
transaction-cost or tax-lot modelling, no minimum-trade thresholds. It is a
planning illustration of allocation drift, not a trade instruction and not
investment advice.
"""

from __future__ import annotations

from typing import Any

#: Tolerance for the target-weight sum check.
_WEIGHT_SUM_TOL = 1e-6


def rebalance(
    *,
    holdings: dict[str, float],
    target_weights: dict[str, float],
) -> dict[str, Any]:
    """Drift and trades to move ``holdings`` to ``target_weights``.

    Args:
        holdings: Current value per asset id (each >= 0; total > 0).
        target_weights: Target weight per asset id (each >= 0; sum to 1).

    Returns:
        ``totalValue``, ``turnover`` (sum of buys = sum of sells, the one-way
        turnover), and ``perAsset`` — one row per id present in either map, each
        ``{id, currentWeight, targetWeight, drift, tradeAmount}`` (drift =
        current − target; tradeAmount > 0 buy, < 0 sell), sorted by id.
    """
    if not holdings:
        raise ValueError("holdings must be a non-empty mapping")
    if not target_weights:
        raise ValueError("target_weights must be a non-empty mapping")
    if any(v < 0 for v in holdings.values()):
        raise ValueError("holding values must be >= 0")
    if any(w < 0 for w in target_weights.values()):
        raise ValueError("target weights must be >= 0")

    total = sum(holdings.values())
    if total <= 0:
        raise ValueError("total holdings value must be > 0")
    weight_sum = sum(target_weights.values())
    if abs(weight_sum - 1.0) > _WEIGHT_SUM_TOL:
        raise ValueError(f"target weights sum to {weight_sum:.4f}, must sum to 1")

    per_asset: list[dict[str, Any]] = []
    turnover = 0.0
    for asset_id in sorted(set(holdings) | set(target_weights)):
        current_weight = holdings.get(asset_id, 0.0) / total
        target_weight = target_weights.get(asset_id, 0.0)
        trade = (target_weight - current_weight) * total
        if trade > 0:
            turnover += trade
        per_asset.append(
            {
                "id": asset_id,
                "currentWeight": round(current_weight, 4),
                "targetWeight": round(target_weight, 4),
                "drift": round(current_weight - target_weight, 4),
                "tradeAmount": round(trade, 2),
            }
        )

    return {
        "totalValue": round(total, 2),
        "turnover": round(turnover, 2),
        "perAsset": per_asset,
    }


_TRIM_BUCKET_ORDER = {"traditional": 0, "roth": 1, "taxable": 2, "unknown": 3}


def tax_aware_trim_preview(
    *,
    target_raise_usd: float,
    lots: list[dict[str, Any]],
    short_term_tax_rate: float = 0.37,
    long_term_tax_rate: float = 0.20,
) -> dict[str, Any]:
    """Read-only LTFO + IRA/Roth-first trim proposal (never executes orders).

    Priority order:
      1. Traditional IRA lots (no immediate capital-gains event).
      2. Roth IRA lots (no capital-gains event, preserved after Traditional).
      3. Taxable lots ordered by lowest estimated tax friction per dollar raised
         (LTFO — losses / lowest gain-per-dollar first, weighted by ST vs LT rate).
      4. Unknown-bucket lots last (flagged explicitly).

    Zero silent zeros: if a taxable lot lacks ``costBasisUsd``, this function
    sets ``missingCostBasis: True`` and ``estimatedTaxUsd: None`` — it NEVER
    assumes a ``$0`` cost basis.
    """
    if target_raise_usd <= 0:
        raise ValueError("target_raise_usd must be > 0")
    if not (0.0 <= short_term_tax_rate <= 1.0) or not (0.0 <= long_term_tax_rate <= 1.0):
        raise ValueError("tax rates must be fractions in [0, 1]")
    if not lots:
        raise ValueError("lots must be a non-empty list")

    enriched: list[tuple[tuple[int, int, float, str], dict[str, Any]]] = []
    for item in lots:
        lot_id = item.get("lotId")
        symbol = item.get("symbol")
        bucket = item.get("taxBucket", "unknown")
        market_value = item.get("marketValueUsd")
        if not isinstance(lot_id, str) or not lot_id.strip():
            raise ValueError("each lot requires a non-empty string lotId")
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError(f"lot {lot_id} requires a non-empty string symbol")
        if bucket not in _TRIM_BUCKET_ORDER:
            raise ValueError(f"lot {lot_id} has invalid taxBucket: {bucket!r}")
        if (
            isinstance(market_value, bool)
            or not isinstance(market_value, (int, float))
            or market_value <= 0
        ):
            raise ValueError(f"lot {lot_id} requires marketValueUsd > 0")

        raw_basis = item.get("costBasisUsd")
        has_basis = (
            raw_basis is not None
            and not isinstance(raw_basis, bool)
            and isinstance(raw_basis, (int, float))
        )
        holding_period = item.get("holdingPeriod", "unknown")
        if holding_period not in ("short_term", "long_term", "unknown"):
            raise ValueError(f"lot {lot_id} has invalid holdingPeriod: {holding_period!r}")
        wash_risk = bool(item.get("recentPurchaseWithin30Days", False))

        mv = float(market_value)
        bucket_rank = _TRIM_BUCKET_ORDER[bucket]

        if bucket in ("traditional", "roth"):
            tax_per_dollar: float | None = 0.0
            sort_sub = (0, 0.0)
            missing_basis = False
            gain_ratio: float | None = None
        elif (
            bucket == "taxable"
            and raw_basis is not None
            and not isinstance(raw_basis, bool)
            and isinstance(raw_basis, (int, float))
        ):
            basis = float(raw_basis)
            if basis < 0:
                raise ValueError(f"lot {lot_id} costBasisUsd must be >= 0")
            rate = short_term_tax_rate if holding_period != "long_term" else long_term_tax_rate
            gain_ratio = (mv - basis) / mv
            tax_per_dollar = max(0.0, gain_ratio) * rate if gain_ratio > 0 else gain_ratio * rate
            # Wash-sale-flagged loss lots sort after non-flagged lots of equal tax friction.
            sort_sub = (1 if (wash_risk and gain_ratio < 0) else 0, tax_per_dollar)
            missing_basis = False
        else:
            tax_per_dollar = None
            sort_sub = (2, float("inf"))
            missing_basis = bucket == "taxable" and not has_basis
            gain_ratio = None

        enriched.append(
            (
                (bucket_rank, sort_sub[0], sort_sub[1], lot_id.strip()),
                {
                    "lotId": lot_id.strip(),
                    "symbol": symbol.strip().upper(),
                    "taxBucket": bucket,
                    "holdingPeriod": holding_period,
                    "marketValueUsd": mv,
                    "costBasisUsd": (
                        float(raw_basis)
                        if raw_basis is not None
                        and not isinstance(raw_basis, bool)
                        and isinstance(raw_basis, (int, float))
                        else None
                    ),
                    "missingCostBasis": missing_basis,
                    "washSaleWindow30d": wash_risk,
                    "taxPerDollar": tax_per_dollar,
                    "gainRatio": gain_ratio,
                },
            )
        )

    enriched.sort(key=lambda pair: pair[0])

    remaining = float(target_raise_usd)
    proposed_trims: list[dict[str, Any]] = []
    total_estimated_tax = 0.0
    any_missing_basis = False
    wash_sale_count = 0

    for _, lot in enriched:
        if remaining <= 1e-6:
            break
        trim_usd = min(lot["marketValueUsd"], remaining)
        remaining -= trim_usd
        if lot["washSaleWindow30d"]:
            wash_sale_count += 1
        est_tax: float | None
        if lot["taxPerDollar"] is None:
            est_tax = None
            if lot["missingCostBasis"]:
                any_missing_basis = True
        else:
            est_tax = round(trim_usd * lot["taxPerDollar"], 2)
            total_estimated_tax += est_tax

        proposed_trims.append(
            {
                "lotId": lot["lotId"],
                "symbol": lot["symbol"],
                "taxBucket": lot["taxBucket"],
                "holdingPeriod": lot["holdingPeriod"],
                "trimAmountUsd": round(trim_usd, 2),
                "costBasisUsd": round(lot["costBasisUsd"], 2)
                if lot["costBasisUsd"] is not None
                else None,
                "missingCostBasis": lot["missingCostBasis"],
                "washSaleWindow30d": lot["washSaleWindow30d"],
                "estimatedTaxUsd": est_tax,
            }
        )

    raised = round(float(target_raise_usd) - max(0.0, remaining), 2)
    return {
        "readOnlyProposal": True,
        "executesOrders": False,
        "targetRaiseUsd": round(float(target_raise_usd), 2),
        "proposedRaiseUsd": raised,
        "shortfallUsd": round(max(0.0, remaining), 2),
        "estimatedTaxUsd": None if any_missing_basis else round(total_estimated_tax, 2),
        "hasMissingCostBasis": any_missing_basis,
        "washSaleFlaggedCount": wash_sale_count,
        "proposedTrims": proposed_trims,
        "note": (
            "Read-only LTFO / IRA-first trim proposal. Executes no orders. "
            "Taxable lots missing cost basis are flagged explicitly and never assumed $0 basis."
        ),
    }


__all__ = ["rebalance", "tax_aware_trim_preview"]
