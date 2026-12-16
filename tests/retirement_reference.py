# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Export deterministic synthetic annual cash flows with python -m tests.retirement_reference.

No input files or network. The oracle is project_cash_flow, including the tax
recalculation on depletion. The trace deliberately excludes balances and actual
draws. Consumers must compute those independently. Money is USD, rates are
fractions and all year labels denote the start of the projection year.
Trace amounts use Python's shortest round-trip text for binary64 values,
including exponent form. Consumers parse them as binary64.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import FrameType
from typing import Any

from nexus_core.engine.planning import cash_flow_projection as engine

CONTRACT = "retirement.cashflow.v1"
REFERENCE = "c53e50e1d06d9a42f90115f806533f4cde0e70d7"
ROOT = Path(__file__).resolve().parents[1]
FACTS = {
    "base_year": 2026,
    "current_age": 64,
    "current_income": "96000.12",
    "current_portfolio": "200000.05",
    "retirement_income": "28000.00",
}
SCENARIO = {
    "retirement_age": 65,
    "terminal_age": 68,
    "current_expenses": "45000.00",
    "current_liabilities": "15000.00",
    "income_growth_rate": "0.03",
    "expense_inflation_rate": "0.025",
    "expected_return": "0.05",
    "filing_status": "married_joint",
    "tax_year": 2026,
}


def digest(value: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def reference(**inputs: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Observe only direct calls by the projection on this thread, without replacing any code."""
    trace: list[dict[str, Any]] = []
    project = engine.project_cash_flow
    solver = engine._withdrawal_and_tax

    def observe(frame: FrameType, event: str, value: Any) -> None:
        parent = frame.f_back
        if event != "return" or parent is None or parent.f_code is not project.__code__:
            return
        if frame.f_code is solver.__code__:
            required, tax = value
            trace.append(
                {
                    "year": inputs["base_year"] + len(trace),
                    "required_draw": repr(float(required)),
                    "tax": repr(float(tax)),
                }
            )
        elif frame.f_code is engine.ordinary_tax.__code__:
            # Only the capped draw calls ordinary_tax directly from the projection.
            trace[-1]["tax"] = repr(float(value))

    previous = sys.getprofile()
    try:
        sys.setprofile(observe)
        result = project(**inputs)
    finally:
        sys.setprofile(previous)
    if len(trace) != len(result["years"]):
        raise ValueError("one solver trace required per year")
    for row, entry in zip(result["years"], trace, strict=True):
        if row["year"] != entry["year"] or row["taxes"] != round(float(entry["tax"]), 2):
            raise ValueError("annual tax trace disagrees with projection")
    return result, trace


def published(row: dict[str, Any]) -> dict[str, Any]:
    def field(key: str, value: Any) -> Any:
        if not isinstance(value, float):
            return value
        digits = (
            4
            if key == "effectiveRate"
            else 6
            if key.endswith("Rate") or key == "expectedReturn"
            else 2
        )
        return f"{value:.{digits}f}"

    return {key: field(key, value) for key, value in row.items()}


def case(name: str, **changes: Any) -> dict[str, Any]:
    args = {**FACTS, **SCENARIO}
    if changes.keys() - args.keys():
        raise ValueError("unsupported input")
    args.update(changes)
    facts = {key: args[key] for key in FACTS}
    scenario = {key: args[key] for key in SCENARIO}
    result, trace = reference(
        **{
            key: float(value) if isinstance(value, str) and key != "filing_status" else value
            for key, value in args.items()
        }
    )
    identity = {
        "contract": CONTRACT,
        "facts_sha256": digest(facts),
        "scenario_sha256": digest(scenario),
    }
    years = []
    for row in result["years"]:
        # The single-portfolio reference reports an actual draw as negative net flow.
        years.append(published(row | {"withdrawal": max(0.0, -row["netCashFlow"])}))
    return {
        "name": name,
        "input": identity | {"facts": facts, "scenario": scenario, "trace": trace},
        "expected": identity
        | {
            "status": "ok",
            "missing": [],
            "tax_source": "inherited",
            "years": years,
            **{key: published(result[key]) for key in ("aggregate", "lifetimeTax", "assumptions")},
        },
    }


def export() -> dict[str, Any]:
    cases = [
        case("transition"),
        case(
            "working_surplus",
            current_age=41,
            retirement_age=70,
            terminal_age=45,
            filing_status="single",
        ),
        case("already_retired", current_age=70, terminal_age=75, expected_return="-0.125"),
        case(
            "capped_tax",
            current_portfolio="37000.35",
            current_income="0",
            current_expenses="98000",
            retirement_income="23000",
            filing_status="single",
        ),
        case(
            "all_zero",
            current_income="0",
            current_portfolio="0",
            retirement_income="0",
            current_expenses="0",
            current_liabilities="0",
        ),
        case(
            "half_cent",
            current_portfolio="123.125",
            current_income="0.375",
            retirement_income="0.125",
            current_expenses="0",
            expected_return="0",
            expense_inflation_rate="0",
        ),
        case(
            "resolved_share",
            current_age=46,
            terminal_age=95,
            current_portfolio="70000.0001",
            current_income="81000.0000",
            retirement_income="18000.0000",
            current_liabilities="0",
            current_expenses="45000.0000",
        ),
    ]
    return {
        "reference": REFERENCE,
        "lock_sha256": hashlib.sha256((ROOT / "requirements-serve.lock").read_bytes()).hexdigest(),
        "engine_sha256": hashlib.sha256(Path(engine.__file__).read_bytes()).hexdigest(),
        "cases": cases,
    }


if __name__ == "__main__":
    print(json.dumps(export(), indent=2, sort_keys=True, allow_nan=False))
