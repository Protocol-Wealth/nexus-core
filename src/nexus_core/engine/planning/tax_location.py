# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Dammon-Spatt-Zhang (2004) Tax-Location Scorecard (educational).

Evaluates where asset classes sit across tax buckets (``taxable``,
``traditional``, ``roth``, or explicit ``unknown``). Classic asset-location
intuition:
  - Tax-inefficient yield / ordinary-income assets (taxable bonds, REITs, high-
    dividend strategies) belong in tax-deferred (Traditional) accounts first.
  - High-expected-growth equity belongs in tax-free (Roth) or taxable (capital
    gains + step-up / loss harvesting) rather than crowding Traditional IRA.
  - Tax-efficient equity (broad low-turnover ETFs, municipal bonds) fits well in
    taxable accounts.

Pure and deterministic — zero I/O, zero advice or trade execution, zero silent
zeros: unknown tax buckets and unclassified asset efficiency classes are surfaced
explicitly rather than folded into ``taxable`` or ``0``.
"""

from __future__ import annotations

from typing import Any, Literal

TaxBucket = Literal["taxable", "traditional", "roth", "unknown"]
EfficiencyClass = Literal[
    "tax_inefficient_yield",
    "high_growth_equity",
    "tax_efficient_equity",
    "cash_like",
    "unclassified",
]

_VALID_BUCKETS = frozenset({"taxable", "traditional", "roth", "unknown"})
_VALID_EFFICIENCY = frozenset(
    {
        "tax_inefficient_yield",
        "high_growth_equity",
        "tax_efficient_equity",
        "cash_like",
        "unclassified",
    }
)


def tax_location_scorecard(
    *,
    holdings: list[dict[str, Any]],
) -> dict[str, Any]:
    """Score portfolio asset placement across tax buckets.

    Each item in ``holdings`` must supply:
      - ``id`` (str): opaque holding/asset-class identifier
      - ``valueUsd`` (float >= 0)
      - ``taxBucket`` (``taxable`` | ``traditional`` | ``roth`` | ``unknown``)
      - ``efficiencyClass`` (``tax_inefficient_yield`` | ``high_growth_equity`` |
        ``tax_efficient_equity`` | ``cash_like`` | ``unclassified``)
    """
    if not holdings:
        raise ValueError("holdings must be a non-empty list")

    bucket_totals: dict[str, float] = {
        "taxable": 0.0,
        "traditional": 0.0,
        "roth": 0.0,
        "unknown": 0.0,
    }
    efficiency_totals: dict[str, float] = {
        "tax_inefficient_yield": 0.0,
        "high_growth_equity": 0.0,
        "tax_efficient_equity": 0.0,
        "cash_like": 0.0,
        "unclassified": 0.0,
    }
    normalized: list[dict[str, Any]] = []
    total_value = 0.0

    for item in holdings:
        hid = item.get("id")
        if not isinstance(hid, str) or not hid.strip():
            raise ValueError("each holding requires a non-empty string id")
        val = item.get("valueUsd")
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0:
            raise ValueError(f"holding {hid} requires numeric valueUsd >= 0")
        bucket = item.get("taxBucket", "unknown")
        if bucket not in _VALID_BUCKETS:
            raise ValueError(f"holding {hid} has invalid taxBucket: {bucket!r}")
        eff = item.get("efficiencyClass", "unclassified")
        if eff not in _VALID_EFFICIENCY:
            raise ValueError(f"holding {hid} has invalid efficiencyClass: {eff!r}")

        fval = float(val)
        total_value += fval
        bucket_totals[bucket] += fval
        efficiency_totals[eff] += fval
        normalized.append(
            {
                "id": hid.strip(),
                "valueUsd": fval,
                "taxBucket": bucket,
                "efficiencyClass": eff,
            }
        )

    if total_value <= 0:
        raise ValueError("total holdings valueUsd must be > 0")

    has_traditional_capacity = bucket_totals["traditional"] > 0
    has_roth_or_taxable = (bucket_totals["roth"] + bucket_totals["taxable"]) > 0

    mismatches: list[dict[str, Any]] = []
    misplaced_value = 0.0
    classified_value = 0.0
    unclassified_or_unknown_value = 0.0

    for row in normalized:
        val = row["valueUsd"]
        bucket = row["taxBucket"]
        eff = row["efficiencyClass"]

        if bucket == "unknown" or eff == "unclassified":
            unclassified_or_unknown_value += val
            continue
        if eff == "cash_like":
            classified_value += val
            continue

        classified_value += val
        if eff == "tax_inefficient_yield" and bucket == "taxable" and has_traditional_capacity:
            misplaced_value += val
            mismatches.append(
                {
                    "id": row["id"],
                    "valueUsd": round(val, 2),
                    "currentBucket": bucket,
                    "preferredBucket": "traditional",
                    "efficiencyClass": eff,
                    "reason": (
                        "Tax-inefficient yield held in a taxable account while tax-deferred "
                        "capacity exists (Dammon-Spatt-Zhang rule)."
                    ),
                }
            )
        elif eff == "high_growth_equity" and bucket == "traditional" and has_roth_or_taxable:
            preferred = "roth" if bucket_totals["roth"] > 0 else "taxable"
            misplaced_value += val
            mismatches.append(
                {
                    "id": row["id"],
                    "valueUsd": round(val, 2),
                    "currentBucket": bucket,
                    "preferredBucket": preferred,
                    "efficiencyClass": eff,
                    "reason": (
                        f"High-growth equity held in a traditional account where gains are "
                        f"taxed as ordinary income on withdrawal; {preferred} is typically preferred."
                    ),
                }
            )

    score: float | None = None
    if classified_value > 0:
        score = round(max(0.0, min(100.0, (1.0 - misplaced_value / classified_value) * 100.0)), 1)

    return {
        "methodology": "dammon_spatt_zhang_2004",
        "readOnly": True,
        "totalValueUsd": round(total_value, 2),
        "classifiedValueUsd": round(classified_value, 2),
        "unclassifiedOrUnknownValueUsd": round(unclassified_or_unknown_value, 2),
        "misplacedValueUsd": round(misplaced_value, 2),
        "score": score,
        "bucketTotalsUsd": {k: round(v, 2) for k, v in bucket_totals.items()},
        "bucketWeights": {k: round(v / total_value, 4) for k, v in bucket_totals.items()},
        "efficiencyTotalsUsd": {k: round(v, 2) for k, v in efficiency_totals.items()},
        "mismatches": mismatches,
        "note": (
            "Educational tax-location illustration based on Dammon, Spatt, and Zhang (2004). "
            "Not tax advice or a trade instruction."
        ),
    }


__all__ = ["tax_location_scorecard"]
