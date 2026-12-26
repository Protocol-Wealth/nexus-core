# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Couple Social Security claiming-age optimizer (educational, PII-free).

Evaluates all 81 claiming-age pairs (62-70 x 62-70) for two workers on a
shared nominal or discounted timeline using:
- Each worker's own claiming factor (early reduction / delayed credits) via
  :func:`nexus_core.engine.planning.social_security._benefit_factor`.
- The **SSA spousal excess rule**: while both spouses are alive and both have
  claimed, the lower-PIA spouse receives ``max(0, spousal_rate * higher_pia -
  max(own_pia, own_benefit)) * spouse_benefit_reduction_factor(spousal_claim_age, own_fra)``
  added on top of their own claimed benefit.
- The **survivor benefit with widow(er) limit (RIB-LIM)**: reduce the deceased's
  PIA including delayed credits for the survivor's age at first payment, then
  cap it at the larger of 82.5% of PIA and the deceased's benefit at death.
  Only the amount above the survivor's own benefit is paid as a supplement.

Educational illustration only — not an SSA benefit determination or financial advice.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Any

from nexus_core.disclaimers import MC_DISCLAIMER
from nexus_core.engine.planning.social_security import (
    _MAX_CLAIM_AGE,
    _MIN_CLAIM_AGE,
    _benefit_factor,
    spouse_benefit_reduction_factor,
)

_MIN_SURVIVOR_AGE = 60
_RIB_LIM_FLOOR_RATE = 0.825
_MIN_SURVIVOR_FACTOR = 0.715


def survivor_reduction_factor(*, survivor_age: int, survivor_fra_age: int = 67) -> float:
    """Linear SSA survivor reduction factor from 71.5% at age 60 to 100% at FRA."""
    if survivor_age >= survivor_fra_age:
        return 1.0
    effective_age = max(_MIN_SURVIVOR_AGE, survivor_age)
    span_months = max(1, (survivor_fra_age - _MIN_SURVIVOR_AGE) * 12)
    months_early = (survivor_fra_age - effective_age) * 12
    reduction = (1.0 - _MIN_SURVIVOR_FACTOR) * (months_early / span_months)
    return max(_MIN_SURVIVOR_FACTOR, round(1.0 - reduction, 6))


@dataclass(frozen=True, slots=True)
class CoupleClaimPairScore:
    """Evaluated lifetime total for one ``(primary_claim_age, spouse_claim_age)`` pair."""

    primary_claim_age: int
    spouse_claim_age: int
    own_lifetime_benefit: float
    spousal_excess_lifetime_benefit: float
    survivor_lifetime_benefit: float
    total_lifetime_benefit: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "primaryClaimAge": self.primary_claim_age,
            "spouseClaimAge": self.spouse_claim_age,
            "ownLifetimeBenefit": round(self.own_lifetime_benefit, 2),
            "spousalExcessLifetimeBenefit": round(self.spousal_excess_lifetime_benefit, 2),
            "survivorLifetimeBenefit": round(self.survivor_lifetime_benefit, 2),
            "totalLifetimeBenefit": round(self.total_lifetime_benefit, 2),
        }


def _evaluate_pair(
    *,
    primary_pia: float,
    spouse_pia: float,
    primary_claim_age: int,
    spouse_claim_age: int,
    primary_fra_age: int,
    spouse_fra_age: int,
    primary_life_expectancy: int,
    spouse_life_expectancy: int,
    spousal_rate: float,
    discount_rate: float,
    start_age: int,
) -> CoupleClaimPairScore:
    primary_own_mo = primary_pia * _benefit_factor(primary_claim_age, primary_fra_age)
    spouse_own_mo = spouse_pia * _benefit_factor(spouse_claim_age, spouse_fra_age)

    # Delayed credits increase the offset, but early filing cannot lower it below PIA.
    both_claimed_age = max(primary_claim_age, spouse_claim_age)
    primary_spousal_excess_raw = max(
        0.0, spousal_rate * spouse_pia - max(primary_pia, primary_own_mo)
    )
    spouse_spousal_excess_raw = max(
        0.0, spousal_rate * primary_pia - max(spouse_pia, spouse_own_mo)
    )
    primary_spousal_mo = primary_spousal_excess_raw * spouse_benefit_reduction_factor(
        claim_age=both_claimed_age,
        fra_age=primary_fra_age,
    )
    spouse_spousal_mo = spouse_spousal_excess_raw * spouse_benefit_reduction_factor(
        claim_age=both_claimed_age,
        fra_age=spouse_fra_age,
    )

    first_death = min(primary_life_expectancy, spouse_life_expectancy)
    if primary_life_expectancy <= spouse_life_expectancy:
        deceased_pia, deceased_fra = primary_pia, primary_fra_age
        claim_age, survivor_fra = primary_claim_age, spouse_fra_age
    else:
        deceased_pia, deceased_fra = spouse_pia, spouse_fra_age
        claim_age, survivor_fra = spouse_claim_age, primary_fra_age

    # Before filing, retain PIA plus any credits earned through death (at most age 70).
    benefit_age = claim_age
    if first_death < claim_age:
        benefit_age = max(first_death, deceased_fra)
    deceased_benefit = deceased_pia * _benefit_factor(benefit_age, deceased_fra)
    rib_lim = max(_RIB_LIM_FLOOR_RATE * deceased_pia, deceased_benefit)
    surv_factor = survivor_reduction_factor(
        survivor_age=first_death + 1, survivor_fra_age=survivor_fra
    )
    survivor_mo = min(rib_lim, max(deceased_pia, deceased_benefit) * surv_factor)

    own_total = 0.0
    spousal_total = 0.0
    survivor_total = 0.0

    # Integer annual-step timeline assuming equal birth years (same age index).
    max_age = max(primary_life_expectancy, spouse_life_expectancy)
    for age in range(start_age, max_age + 1):
        years_ahead = max(0, age - start_age)
        df = 1.0 / ((1.0 + discount_rate) ** years_ahead) if discount_rate > 0.0 else 1.0
        p_alive = age <= primary_life_expectancy
        s_alive = age <= spouse_life_expectancy

        if p_alive and s_alive:
            if age >= primary_claim_age:
                own_total += primary_own_mo * 12.0 * df
            if age >= spouse_claim_age:
                own_total += spouse_own_mo * 12.0 * df
            if age >= both_claimed_age:
                spousal_total += (primary_spousal_mo + spouse_spousal_mo) * 12.0 * df
        else:
            if p_alive:
                own_pay = primary_own_mo if age >= primary_claim_age else 0.0
            else:
                own_pay = spouse_own_mo if age >= spouse_claim_age else 0.0
            own_total += own_pay * 12.0 * df
            survivor_total += max(0.0, survivor_mo - own_pay) * 12.0 * df

    return CoupleClaimPairScore(
        primary_claim_age=primary_claim_age,
        spouse_claim_age=spouse_claim_age,
        own_lifetime_benefit=own_total,
        spousal_excess_lifetime_benefit=spousal_total,
        survivor_lifetime_benefit=survivor_total,
        total_lifetime_benefit=own_total + spousal_total + survivor_total,
    )


def optimize_couple_social_security(
    *,
    primary_pia_monthly: float,
    spouse_pia_monthly: float,
    primary_life_expectancy: int,
    spouse_life_expectancy: int,
    primary_fra_age: int = 67,
    spouse_fra_age: int = 67,
    spousal_rate: float = 0.5,
    discount_rate: float = 0.0,
    top_n: int = 5,
) -> dict[str, Any]:
    """Find optimal ``(primary_claim_age, spouse_claim_age)`` over ages 62–70.

    Args:
        primary_pia_monthly: Primary worker's monthly PIA at FRA (>= 0).
        spouse_pia_monthly: Spouse's monthly PIA at FRA (>= 0).
        primary_life_expectancy: Assumed age through which primary receives benefits (>= 62).
        spouse_life_expectancy: Assumed age through which spouse receives benefits (>= 62).
        primary_fra_age: Primary FRA in (62, 70] (default 67).
        spouse_fra_age: Spouse FRA in (62, 70] (default 67).
        spousal_rate: Statutory spousal fraction (default ``0.5``).
        discount_rate: Annual real discount rate in [0, 0.15] (default ``0.0`` nominal).
        top_n: Number of top claiming pairs to return (default ``5``).

    Returns:
        Dictionary with ``optimal``, ``topPairs``, ``allPairsCount`` (81),
        ``discountRate``, ``assumptions``, and ``disclaimer``.
    """
    if not isfinite(primary_pia_monthly) or not isfinite(spouse_pia_monthly):
        raise ValueError("PIAs must be finite")
    if primary_pia_monthly < 0.0 or spouse_pia_monthly < 0.0:
        raise ValueError("PIAs must be non-negative")
    if primary_pia_monthly == 0.0 and spouse_pia_monthly == 0.0:
        raise ValueError("at least one spouse must have a positive PIA")
    if not isinstance(primary_life_expectancy, int) or not isinstance(spouse_life_expectancy, int):
        raise ValueError("life expectancies must be integers")
    if primary_life_expectancy < _MIN_CLAIM_AGE or spouse_life_expectancy < _MIN_CLAIM_AGE:
        raise ValueError(f"life expectancies must be >= {_MIN_CLAIM_AGE}")
    if not _MIN_CLAIM_AGE < primary_fra_age <= _MAX_CLAIM_AGE:
        raise ValueError("primary_fra_age must be in (62, 70]")
    if not _MIN_CLAIM_AGE < spouse_fra_age <= _MAX_CLAIM_AGE:
        raise ValueError("spouse_fra_age must be in (62, 70]")
    if not 0.0 <= spousal_rate <= 1.0:
        raise ValueError("spousal_rate must be in [0, 1]")
    if not 0.0 <= discount_rate <= 0.15:
        raise ValueError("discount_rate must be in [0, 0.15]")
    if top_n < 1:
        raise ValueError("top_n must be >= 1")

    scores: list[CoupleClaimPairScore] = []
    for p_age in range(_MIN_CLAIM_AGE, _MAX_CLAIM_AGE + 1):
        for s_age in range(_MIN_CLAIM_AGE, _MAX_CLAIM_AGE + 1):
            scores.append(
                _evaluate_pair(
                    primary_pia=primary_pia_monthly,
                    spouse_pia=spouse_pia_monthly,
                    primary_claim_age=p_age,
                    spouse_claim_age=s_age,
                    primary_fra_age=primary_fra_age,
                    spouse_fra_age=spouse_fra_age,
                    primary_life_expectancy=primary_life_expectancy,
                    spouse_life_expectancy=spouse_life_expectancy,
                    spousal_rate=spousal_rate,
                    discount_rate=discount_rate,
                    start_age=_MIN_CLAIM_AGE,
                )
            )

    ranked = sorted(
        scores,
        key=lambda row: (
            -round(row.total_lifetime_benefit, 2),
            row.primary_claim_age,
            row.spouse_claim_age,
        ),
    )
    optimal = ranked[0]
    assumptions = [
        "Equal birth years assumed. Whole-year claims from 62 to 70, with full payments "
        "through each assumed death age and annual discounting to age 62. No COLA.",
        "Totals tied to the cent favor earlier primary then earlier spouse claims. "
        "A claim age after death represents no own claim.",
        "Spousal excess starts when both have filed. Subtract the larger of own PIA and "
        "own benefit from the spousal fraction of the other PIA, then reduce any positive "
        "excess for early filing at that start age.",
        "Survivor payments start the year after the first death, without optimizing that "
        "date. Survivor FRA equals retirement FRA. The factor rises linearly from 71.5% "
        "at 60 to 100% at FRA and is fixed at the starting age, rounded to six decimals.",
        "Apply that factor to the deceased's PIA plus credits earned until filing or death "
        "(up to 70), then cap at the greater of 82.5% of PIA and the benefit at death. "
        "Only the excess over the survivor's own payments counts as survivor benefit.",
        "Excludes earnings test, taxation of benefits, WEP/GPO, divorced-spouse, and child-in-care rules.",
    ]
    if optimal.primary_claim_age > primary_life_expectancy:
        assumptions.append("In the optimal pair the primary does not live to claim.")
    if optimal.spouse_claim_age > spouse_life_expectancy:
        assumptions.append("In the optimal pair the spouse does not live to claim.")
    return {
        "optimal": optimal.to_dict(),
        "topPairs": [row.to_dict() for row in ranked[:top_n]],
        "allPairsCount": len(ranked),
        "discountRate": discount_rate,
        "assumptions": assumptions,
        "disclaimer": MC_DISCLAIMER,
    }


__all__ = [
    "CoupleClaimPairScore",
    "optimize_couple_social_security",
    "survivor_reduction_factor",
]
