# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Translate anonymous household years to one static Monte Carlo spending schedule."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

from .contract import PlanningInputError


class _Input(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, strict=True, extra="forbid", allow_inf_nan=False
    )


class _NoneConfirmed(_Input):
    kind: Literal["none"]


class _Benefit(_Input):
    kind: Literal["benefit"]
    annual_amount: float = Field(gt=0)
    start_year: int = Field(ge=1000, le=9999)
    cola_rate: float = Field(default=0, ge=0, le=1)


class _Person(_Input):
    current_age: int = Field(gt=0, lt=120)
    terminal_age: int = Field(gt=0, le=120)
    benefit: _NoneConfirmed | _Benefit = Field(discriminator="kind")

    @property
    def years(self) -> int:
        return self.terminal_age - self.current_age


class _Household(_Input):
    version: Literal["household.v1"]
    as_of_year: int = Field(ge=1000, le=9999)
    spending_start_year: int = Field(ge=1000, le=9999)
    people: list[_Person] = Field(min_length=1, max_length=2)
    annual_contribution: float = Field(default=0, ge=0)


# Never silently combine an individual timeline, another income source or
# path-dependent guardrails (which replace scheduled draws) with this scope.
_SHARED = {
    "contractVersion",
    "accounts",
    "assetClasses",
    "correlations",
    "returnModel",
    "annualSpend",
    "spendColaRate",
    "paths",
    "seed",
    "pathCacheKey",
}


def household_request(
    body: dict[str, Any],
) -> tuple[dict[str, Any], bool, dict[str, Any] | None]:
    """Return the existing simulation inputs, whether ages can label the output,
    and the household contribution to report (None when there is none)."""
    if set(body) - _SHARED - {"household"}:
        raise PlanningInputError("unsupported or conflicting fields for household.v1")
    try:
        scope = _Household.model_validate(body["household"])
    except ValidationError as exc:
        raise PlanningInputError("invalid household.v1 scope, ages or benefit choice") from exc
    if any(p.years <= 0 for p in scope.people):
        raise PlanningInputError("each terminalAge must exceed currentAge")
    # The longest lived timeline supplies an internal age axis only. The engine
    # subtracts currentAge, so both people share one path indexed by elapsed year.
    axis = max(scope.people, key=lambda p: (p.years, p.current_age))
    start = scope.spending_start_year - scope.as_of_year
    if not 0 <= start < axis.years:
        raise PlanningInputError("spendingStartYear must fall within the projection")
    contribution = None
    if scope.annual_contribution:
        if start == 0:
            raise PlanningInputError("annualContribution needs spendingStartYear after asOfYear")
        # Flat nominal saving each year before spending starts, as the
        # single-person accumulation years model it.
        contribution = {
            "annualAmount": scope.annual_contribution,
            "firstYear": scope.as_of_year,
            "lastYear": scope.spending_start_year - 1,
        }

    schedule = []
    for person in scope.people:
        benefit = person.benefit
        if isinstance(benefit, _NoneConfirmed):
            continue
        offset = benefit.start_year - scope.as_of_year
        if offset < -person.current_age or offset >= person.years:
            raise PlanningInputError("benefit startYear outside the person's lifetime")
        # Current payments are quoted in today's dollars. Do not compound
        # again from a historical start. Schedule end ages are inclusive.
        schedule.append(
            {
                "startAge": axis.current_age + max(0, offset),
                "endAge": axis.current_age + person.years - 1,
                "amount": -benefit.annual_amount,
                "colaRate": benefit.cola_rate,
            }
        )
    # Stable summation order even when the anonymous slots are exchanged.
    schedule.sort(key=lambda row: tuple(row.values()))
    request = {k: v for k, v in body.items() if k in _SHARED}
    request.update(
        currentAge=axis.current_age,
        horizonAge=axis.terminal_age,
        retirementAge=axis.current_age + start,
        spendSchedule=schedule,
    )
    return request, len(scope.people) == 1, contribution
