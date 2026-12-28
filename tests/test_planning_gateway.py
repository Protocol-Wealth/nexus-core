# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Tests for the planning tool-gateway contract."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any

import jsonschema
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.testclient import TestClient

from nexus_core.app.main import create_app
from nexus_core.app.planning import CONTRACT_VERSION, build_planning_router
from nexus_core.app.planning import gateway as planning_gateway
from nexus_core.app.planning.contract import PlanningInfeasibleError, PlanningInputError
from nexus_core.app.planning.tools import _monte_carlo_decumulation_tool, _solve_goal_tool
from nexus_core.data.providers import PriceBar
from nexus_core.engine.planning import household_alm_snapshot, household_alm_snapshot_result_schema
from nexus_core.engine.planning import tables as planning_tables
from nexus_core.engine.planning.tables import _REFERENCE_TAX_TABLE_VERSION_BY_YEAR


class _FakeRegimeEngine:
    """Duck-typed RegimeEngine returning a fixed live classification."""

    def __init__(self, regime: str = "GROWTH") -> None:
        self._regime = regime

    def classify(self) -> SimpleNamespace:
        return SimpleNamespace(regime=self._regime, confidence_score=80)


class _FakeMarket:
    """Canned daily closes for the proxy tickers used by correlation_matrix."""

    _DATES = [f"2026-01-{d:02d}T00:00:00Z" for d in range(1, 13)]
    _SERIES = {"VTI": (100.0, 1.0), "AGG": (50.0, -0.4)}  # base, drift sign

    def get_price_history(
        self, symbol: str, *, days: int = 365, interval: str = "1d"
    ) -> list[PriceBar]:
        if symbol not in self._SERIES:
            return []
        base, k = self._SERIES[symbol]
        closes = [base + k * ((i % 3) - 1) + i * 0.1 for i in range(len(self._DATES))]
        return [
            PriceBar(timestamp=d, open=c, high=c + 1, low=c - 1, close=c, volume=10.0)
            for d, c in zip(self._DATES, closes, strict=True)
        ]


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(
        build_planning_router(market=_FakeMarket(), regime_engine=_FakeRegimeEngine())
    )
    return TestClient(app)


def _planning_router():
    return build_planning_router(market=_FakeMarket(), regime_engine=_FakeRegimeEngine())


def _route_endpoint(path: str) -> Any:
    router = _planning_router()
    return next(route.endpoint for route in router.routes if route.path == path)


def _list_gateway_tools() -> dict[str, Any]:
    endpoint = _route_endpoint("/api/planning/tools")
    return endpoint()


class _JsonRequest:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    async def json(self) -> dict[str, Any]:
        return self._payload


def _call_gateway_tool(tool_id: str, payload: dict[str, Any]) -> JSONResponse | PlainTextResponse:
    endpoint = _route_endpoint("/api/planning/tools/{tool_id}")
    return asyncio.run(endpoint(tool_id, _JsonRequest(payload)))


def _response_json(response: JSONResponse) -> dict[str, Any]:
    return json.loads(response.body)


def _response_text(response: JSONResponse | PlainTextResponse) -> str:
    return response.body.decode()


def test_planning_error_public_messages_are_sanitized() -> None:
    assert PlanningInputError("  field 'age' must be a number  ").public_message == (
        "field 'age' must be a number"
    )
    assert (
        PlanningInputError(
            'Traceback (most recent call last):\n  File "engine.py", line 1'
        ).public_message
        == "invalid planning request"
    )
    assert (
        PlanningInfeasibleError(
            'Traceback (most recent call last):\n  File "solver.py", line 1'
        ).public_message
        == "planning request infeasible"
    )


def test_planning_input_error_response_uses_public_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Request:
        async def json(self) -> dict[str, Any]:
            return {"contractVersion": "0.1.0"}

    def _bad_input(_body: dict[str, Any]) -> dict[str, Any]:
        raise PlanningInputError('Traceback (most recent call last):\n  File "engine.py"')

    monkeypatch.setattr(
        planning_gateway,
        "build_tool_handlers",
        lambda *, market, regime_engine: {"bad_input": _bad_input},
    )
    router = planning_gateway.build_planning_router(
        market=_FakeMarket(), regime_engine=_FakeRegimeEngine()
    )
    endpoint = next(
        route.endpoint for route in router.routes if route.path == "/api/planning/tools/{tool_id}"
    )

    response = asyncio.run(endpoint("bad_input", _Request()))

    assert response.status_code == 400
    assert response.body == b"invalid planning request"


def test_internal_engine_error_logs_without_traceback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class _Request:
        async def json(self) -> dict[str, Any]:
            return {"contractVersion": "0.1.0"}

    def _boom(_body: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("sensitive stack detail")

    monkeypatch.setattr(
        planning_gateway,
        "build_tool_handlers",
        lambda *, market, regime_engine: {"explode": _boom},
    )
    router = planning_gateway.build_planning_router(
        market=_FakeMarket(), regime_engine=_FakeRegimeEngine()
    )
    endpoint = next(
        route.endpoint for route in router.routes if route.path == "/api/planning/tools/{tool_id}"
    )

    with caplog.at_level(logging.WARNING, logger=planning_gateway.__name__):
        response = asyncio.run(endpoint("explode", _Request()))

    assert response.status_code == 500
    assert response.body == b"internal planning engine error"
    records = [record for record in caplog.records if record.name == planning_gateway.__name__]
    assert len(records) == 1
    assert records[0].exc_info is None
    assert "sensitive stack detail" not in records[0].getMessage()
    assert "explode" in records[0].getMessage()


_GLIDE: dict[str, Any] = {
    "contractVersion": "0.1.0",
    "currentAge": 45,
    "retirementAge": 65,
    "horizonAge": 95,
    "startEquityWeight": 0.7,
    "endEquityWeight": 0.3,
    "shape": "linear",
}


def test_glide_path_happy_path() -> None:
    r = _client().post("/api/planning/tools/glide_path", json=_GLIDE)
    assert r.status_code == 200
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    weights = body["equityWeightByAge"]
    assert weights["45"] == 0.7
    assert weights["95"] == 0.3
    assert len(weights) == 51  # currentAge..horizonAge inclusive


def test_planning_response_carries_disclaimer() -> None:
    # Every planning result must carry the educational/not-a-projection disclaimer.
    body = _client().post("/api/planning/tools/glide_path", json=_GLIDE).json()
    disclaimer = body["disclaimer"].lower()
    assert "not investment, tax, legal, or financial advice" in disclaimer
    assert "not predictions" in disclaimer  # MC variant: illustrative, not a forecast


def test_list_tools_version_handshake() -> None:
    body = _list_gateway_tools()
    assert body["contractVersion"] == CONTRACT_VERSION
    assert len(body["tools"]) == 39
    assert "glide_path" in body["tools"]
    assert "correlation_matrix" in body["tools"]
    assert "capital_market_assumptions" in body["tools"]
    assert "historical_blend" in body["tools"]
    assert "inherited_ira_analysis" in body["tools"]
    assert "tax_aware_withdrawal" in body["tools"]
    assert "regime_return_generator" in body["tools"]
    assert "monte_carlo_decumulation" in body["tools"]
    assert "solve_goal" in body["tools"]
    assert "risk_based_guardrails" in body["tools"]
    assert "roth_conversion" in body["tools"]
    assert "sequence_of_returns_stress" in body["tools"]
    assert "rmd" in body["tools"]
    assert "tax_bracket_headroom" in body["tools"]
    assert "social_security_claiming" in body["tools"]
    assert "household_social_security_benefits" in body["tools"]
    assert "regime_conditioned_swr" in body["tools"]
    assert "portfolio_xray" in body["tools"]
    assert "optimize_allocation" in body["tools"]
    assert "risk_profile_score" in body["tools"]
    assert "build_planning_report" in body["tools"]
    assert "project_cash_flow" in body["tools"]
    assert "fire" in body["tools"]
    assert "risk_metrics" in body["tools"]
    assert "performance_analysis" in body["tools"]
    assert "rebalance" in body["tools"]
    assert "cashflow_planning_bridge" in body["tools"]
    assert "household_alm_snapshot" in body["tools"]
    assert "cash_reserve_analysis" in body["tools"]
    assert "budget_pacing_projection" in body["tools"]
    assert "education_funding" in body["tools"]
    assert "education_vehicle_rules" in body["tools"]
    assert "income_layering" in body["tools"]


_MC_PAYLOAD: dict[str, Any] = {
    "contractVersion": "0.1.0",
    "currentAge": 45,
    "retirementAge": 65,
    "horizonAge": 95,
    "accounts": [
        {
            "type": "traditional",
            "balance": 1200000,
            "allocation": {"us_equity": 0.6, "us_bonds": 0.4},
        },
        {"type": "roth", "balance": 300000, "allocation": {"us_equity": 0.8, "us_bonds": 0.2}},
    ],
    "assetClasses": [
        {
            "id": "us_equity",
            "label": "US Equity",
            "expectedReturn": 0.07,
            "volatility": 0.16,
            "lambda": 0.35,
        },
        {
            "id": "us_bonds",
            "label": "US Bonds",
            "expectedReturn": 0.03,
            "volatility": 0.05,
            "lambda": 0.10,
        },
    ],
    "correlations": None,
    "annualSpend": 120000,
    "spendColaRate": 0.025,
    "guaranteedIncome": [
        {"label": "Social Security", "annualAmount": 42000, "startAge": 67, "colaRate": 0.02}
    ],
    "filingStatus": "married_joint",
    "returnModel": "emf_regime",
    "paths": 3000,
    "seed": 12345,
    "pathCacheKey": None,
}


def test_monte_carlo_replays_returned_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    # Control only the fresh draws so a chance collision cannot make this flaky.
    draws = iter((41, 42))
    monkeypatch.setattr(
        "nexus_core.app.planning.tools.secrets", SimpleNamespace(randbelow=lambda _: next(draws))
    )
    client = _client()
    payload = {k: v for k, v in _MC_PAYLOAD.items() if k != "seed"}

    def run(**overrides: int) -> dict[str, Any]:
        response = client.post(
            "/api/planning/tools/monte_carlo_decumulation", json=payload | overrides
        )
        assert response.status_code == 200
        return dict(response.json())

    first, second = run(), run()
    assert (first["seedUsed"], second["seedUsed"]) == (41, 42)
    assert first["terminalValues"] != second["terminalValues"]
    assert run(seed=first["seedUsed"]) == run(seed=41) == first


def test_monte_carlo_default_scenario_non_degenerate() -> None:
    # §5.2 default with retirementAge 65 (accumulate 45→65, then decumulate):
    # a plausible, non-degenerate result.
    r = _client().post("/api/planning/tools/monte_carlo_decumulation", json=_MC_PAYLOAD)
    assert r.status_code == 200
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    assert 0.0 < body["successProbability"] <= 1.0
    assert set(body["terminalValues"]) == {"p10", "p25", "p50", "p75", "p90"}
    assert body["terminalValues"]["p90"] > 0  # upside paths retain wealth
    assert len(body["medianBalanceByYear"]) == 50  # horizonAge - currentAge
    assert body["successProbabilityConfidenceInterval"]["method"] == "wilson"
    assert set(body["depletionStats"]["depletionAgePercentiles"]) == {"p10", "p50", "p90"}
    assert len(body["depletionCurve"]) == 50
    assert body["conditionalShortfall"]["basis"] == "cumulative_unmet_portfolio_withdrawal_nominal"
    assert body["firstDecadeReturnVsOutcome"]["years"] == 10
    assert len(body["firstDecadeReturnVsOutcome"]["deciles"]) == 10
    assert len(body["regimePathSummary"]) == 50  # emf_regime populated
    assert body["seedUsed"] == 12345
    assert body["runManifest"]["manifestVersion"] == "monte_carlo_run_manifest_0.1.0"
    assert len(body["runManifest"]["assumptionsHash"]) == 64
    assert body["runManifest"]["paths"] == 3000


def test_monte_carlo_spend_schedule_late_ltc_bump_lowers_success() -> None:
    base_payload = {
        **_MC_PAYLOAD,
        "currentAge": 60,
        "retirementAge": 67,
        "horizonAge": 95,
        "accounts": [
            {
                "type": "traditional",
                "balance": 1200000,
                "allocation": {"us_equity": 0.6, "us_bonds": 0.4},
            }
        ],
        "annualSpend": 70000,
        "paths": 3000,
        "seed": 6789,
    }
    market = _FakeMarket()
    regime = _FakeRegimeEngine()
    base = _monte_carlo_decumulation_tool(base_payload, market, regime)
    shocked = _monte_carlo_decumulation_tool(
        {
            **base_payload,
            "spendSchedule": [{"mode": "delta", "startAge": 91, "endAge": 95, "amount": 70000}],
        },
        market,
        regime,
    )
    assert shocked["successProbability"] < base["successProbability"]
    assert shocked["depletionStats"]["depletionAgePercentiles"]["p50"] >= 60


def test_monte_carlo_ltc_shock_reports_same_seed_impact() -> None:
    base_payload = {
        **_MC_PAYLOAD,
        "currentAge": 60,
        "retirementAge": 67,
        "horizonAge": 95,
        "accounts": [
            {
                "type": "traditional",
                "balance": 1_200_000,
                "allocation": {"us_equity": 0.6, "us_bonds": 0.4},
            }
        ],
        "annualSpend": 70_000,
        "paths": 3_000,
        "seed": 6789,
        "ltcShock": {
            "onsetAge": 84,
            "annualCost": 120_000,
            "durationYears": 4,
            "costInflation": 0.04,
        },
    }
    body = _monte_carlo_decumulation_tool(base_payload, _FakeMarket(), _FakeRegimeEngine())

    assert body["ltcShock"]["onsetAge"] == 84
    assert body["ltcShock"]["nominalTotalCost"] > 480_000
    assert body["ltcShockImpact"]["basis"] == "same_seed_same_returns_with_vs_without_ltc_shock"
    assert body["ltcShockImpact"]["withShockSuccessProbability"] == body["successProbability"]
    assert body["ltcShockImpact"]["successProbabilityDelta"] <= 0
    assert (
        body["ltcShockImpact"]["baselineTerminalValues"]["p50"]
        >= body["ltcShockImpact"]["withShockTerminalValues"]["p50"]
    )


def test_monte_carlo_ltc_shock_rejects_guardrails_v1_combination() -> None:
    with pytest.raises(PlanningInputError, match="ltcShock and guardrails"):
        _monte_carlo_decumulation_tool(
            {
                **_MC_PAYLOAD,
                "paths": 400,
                "ltcShock": {
                    "onsetAge": 84,
                    "annualCost": 120_000,
                    "durationYears": 4,
                    "costInflation": 0.04,
                },
                "guardrails": {"rule": "guyton_klinger"},
            },
            _FakeMarket(),
            _FakeRegimeEngine(),
        )


def test_monte_carlo_goals_add_ordered_schedule_and_lower_success() -> None:
    base_payload = {
        **_MC_PAYLOAD,
        "paths": 400,
        "seed": 2468,
        "returnModel": "multivariate_normal",
    }
    market = _FakeMarket()
    regime = _FakeRegimeEngine()
    base = _monte_carlo_decumulation_tool(base_payload, market, regime)
    with_goals = _monte_carlo_decumulation_tool(
        {
            **base_payload,
            "goals": [
                {"id": "wish-late", "tier": "wish", "targetAmount": 1_200_000, "yearsToGoal": 20},
                {"id": "need-soon", "tier": "need", "targetAmount": 350_000, "yearsToGoal": 10},
                {"id": "want-soon", "tier": "want", "targetAmount": 250_000, "yearsToGoal": 10},
            ],
        },
        market,
        regime,
    )

    assert with_goals["successProbability"] < base["successProbability"]
    assert with_goals["goalFundingPolicy"] == {
        "mode": "priority_then_earlier_year_then_input_order",
        "basis": "path_level_priority_funding_after_base_spend_before_growth",
    }
    assert [row["id"] for row in with_goals["goalFundingSchedule"]] == [
        "need-soon",
        "want-soon",
        "wish-late",
    ]
    assert [row["projectionYear"] for row in with_goals["goalFundingSchedule"]] == [11, 11, 21]
    assert "goalFunding" in with_goals


def test_monte_carlo_goals_allocate_path_level_by_priority() -> None:
    payload = {
        "contractVersion": "0.1.0",
        "currentAge": 60,
        "retirementAge": 60,
        "horizonAge": 62,
        "accounts": [{"type": "taxable", "balance": 100_000, "allocation": {"cash": 1.0}}],
        "assetClasses": [
            {"id": "cash", "label": "Cash", "expectedReturn": 0.0, "volatility": 0.0, "lambda": 0.0}
        ],
        "correlations": None,
        "annualSpend": 0,
        "spendColaRate": 0,
        "guaranteedIncome": [],
        "filingStatus": "single",
        "returnModel": "multivariate_normal",
        "paths": 50,
        "seed": 1357,
        "goals": [
            {"id": "want-1", "tier": "want", "targetAmount": 80_000, "yearsToGoal": 0},
            {"id": "need-1", "tier": "need", "targetAmount": 80_000, "yearsToGoal": 0},
        ],
    }

    result = _monte_carlo_decumulation_tool(payload, _FakeMarket(), _FakeRegimeEngine())
    by_id = {row["id"]: row for row in result["goalFunding"]["goals"]}

    assert [row["id"] for row in result["goalFundingSchedule"]] == ["need-1", "want-1"]
    assert by_id["need-1"]["fullyFundedProbability"] == 1.0
    assert by_id["need-1"]["fundedAmountPercentiles"]["p50"] == 80_000.0
    assert by_id["want-1"]["fullyFundedProbability"] == 0.0
    assert by_id["want-1"]["fundedAmountPercentiles"]["p50"] == 20_000.0


def test_solve_goal_with_goals_returns_confirmed_goal_funding() -> None:
    body = {
        "contractVersion": "0.1.0",
        "solveFor": "initial_savings",
        "targetSuccess": 0.95,
        "bounds": {"min": 100_000, "max": 220_000},
        "currentAge": 60,
        "retirementAge": 60,
        "horizonAge": 62,
        "accounts": [{"type": "taxable", "balance": 100_000, "allocation": {"cash": 1.0}}],
        "assetClasses": [
            {"id": "cash", "label": "Cash", "expectedReturn": 0.0, "volatility": 0.0, "lambda": 0.0}
        ],
        "correlations": None,
        "annualSpend": 0,
        "spendColaRate": 0,
        "guaranteedIncome": [],
        "returnModel": "multivariate_normal",
        "paths": 50,
        "seed": 1357,
        "goals": [
            {"id": "need-1", "tier": "need", "targetAmount": 80_000, "yearsToGoal": 0},
            {"id": "want-1", "tier": "want", "targetAmount": 80_000, "yearsToGoal": 0},
        ],
    }

    result = _solve_goal_tool(body, _FakeMarket(), _FakeRegimeEngine())

    assert result["solveFor"] == "initial_savings"
    assert result["goalFundingPolicy"]["basis"] == (
        "path_level_priority_funding_after_base_spend_before_growth"
    )
    assert [row["id"] for row in result["goalFundingSchedule"]] == ["need-1", "want-1"]
    assert result["goalFunding"]["goals"][0]["fullyFundedProbability"] == 1.0


def test_monte_carlo_goal_outside_horizon_returns_400() -> None:
    with pytest.raises(PlanningInputError, match="inside the Monte Carlo horizon"):
        _monte_carlo_decumulation_tool(
            {
                **_MC_PAYLOAD,
                "goals": [{"id": "late-1", "targetAmount": 1, "yearsToGoal": 50}],
            },
            _FakeMarket(),
            _FakeRegimeEngine(),
        )


def test_monte_carlo_retirement_age_lifts_success() -> None:
    # Accumulating until 65 must beat withdrawing from 45 (the no-retirementAge case).
    with_ret = (
        _client().post("/api/planning/tools/monte_carlo_decumulation", json=_MC_PAYLOAD).json()
    )
    no_ret = (
        _client()
        .post(
            "/api/planning/tools/monte_carlo_decumulation",
            json={k: v for k, v in _MC_PAYLOAD.items() if k != "retirementAge"},
        )
        .json()
    )
    assert with_ret["successProbability"] > no_ret["successProbability"]


def test_monte_carlo_deterministic() -> None:
    a = _client().post("/api/planning/tools/monte_carlo_decumulation", json=_MC_PAYLOAD).json()
    b = _client().post("/api/planning/tools/monte_carlo_decumulation", json=_MC_PAYLOAD).json()
    assert a == b  # same payload + seed ⇒ identical


def test_monte_carlo_pathcachekey_reuse_not_an_error() -> None:
    r = _client().post(
        "/api/planning/tools/monte_carlo_decumulation",
        json={**_MC_PAYLOAD, "pathCacheKey": "emf-v1-777"},
    )
    assert r.status_code == 200  # reuses seed 777; a stale/unknown key is never an error


def test_monte_carlo_bad_allocation_returns_400() -> None:
    bad = {
        **_MC_PAYLOAD,
        "accounts": [
            {
                "type": "traditional",
                "balance": 1000,
                "allocation": {"us_equity": 0.5, "us_bonds": 0.4},
            }
        ],
    }
    r = _client().post("/api/planning/tools/monte_carlo_decumulation", json=bad)
    assert r.status_code == 400
    assert "sums to" in r.text


def test_monte_carlo_unknown_model_returns_400() -> None:
    r = _client().post(
        "/api/planning/tools/monte_carlo_decumulation",
        json={**_MC_PAYLOAD, "returnModel": "crystal_ball"},
    )
    assert r.status_code == 400


def test_monte_carlo_invalid_spend_schedule_returns_400() -> None:
    with pytest.raises(PlanningInputError, match="spendSchedule mode"):
        _monte_carlo_decumulation_tool(
            {**_MC_PAYLOAD, "spendSchedule": [{"mode": "mystery", "startAge": 91, "amount": 1}]},
            _FakeMarket(),
            _FakeRegimeEngine(),
        )


def test_monte_carlo_guardrails_end_to_end() -> None:
    # A guardrails request returns the dynamic-withdrawal fields end-to-end.
    r = _client().post(
        "/api/planning/tools/monte_carlo_decumulation",
        json={**_MC_PAYLOAD, "guardrails": {"rule": "guyton_klinger"}},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["withdrawalRule"] == "guyton_klinger"
    assert set(body["spendingByYear"]) == {"p10", "p50", "p90"}
    assert len(body["spendingByYear"]["p50"]) == 50
    assert set(body["guardrailActivity"]) == {
        "pathsWithCut",
        "pathsWithRaise",
        "band",
        "cut",
        "raise",
    }
    assert "cutCountPercentiles" in body["guardrailStats"]


def test_monte_carlo_without_guardrails_omits_the_dynamic_fields() -> None:
    body = _client().post("/api/planning/tools/monte_carlo_decumulation", json=_MC_PAYLOAD).json()
    assert "withdrawalRule" not in body
    assert "spendingByYear" not in body


def test_monte_carlo_invalid_guardrails_return_400() -> None:
    for bad, match in (
        ({"rule": "vpw"}, "guyton_klinger"),
        ({"band": 1.5}, "band must be in"),
        ({"cut": -0.1}, "raise and guardrails.cut"),
        ({"inflation": float("nan")}, "inflation must be finite"),
        ({"preservationFinalYears": -2}, "preservationFinalYears"),
        ({"freezeAfterLoss": "yes"}, "freezeAfterLoss"),
    ):
        with pytest.raises(PlanningInputError, match=match):
            _monte_carlo_decumulation_tool(
                {**_MC_PAYLOAD, "guardrails": bad}, _FakeMarket(), _FakeRegimeEngine()
            )


def test_monte_carlo_too_many_asset_classes_returns_400() -> None:
    # SECURITY-AUDIT-2026-06-09 H8: the public, unauthenticated monte_carlo
    # surface allocated a (paths, years, n_assets) array + ran O(n^2)/O(n^3)
    # correlation/Cholesky on an UNBOUNDED asset count — a tiny body amplified
    # to a multi-GB allocation. The asset-count cap rejects it before any work.
    too_many = [
        {
            "id": f"asset_{i}",
            "label": f"Asset {i}",
            "expectedReturn": 0.05,
            "volatility": 0.10,
            "lambda": 0.10,
        }
        for i in range(65)  # > _MAX_ASSET_CLASSES (64)
    ]
    r = _client().post(
        "/api/planning/tools/monte_carlo_decumulation",
        json={**_MC_PAYLOAD, "assetClasses": too_many},
    )
    assert r.status_code == 400
    assert "at most" in r.text  # "assetClasses must have at most 64 entries"


def test_regime_return_generator_live_regime_and_matrix() -> None:
    r = _client().post(
        "/api/planning/tools/regime_return_generator",
        json={
            "contractVersion": "0.1.0",
            "assetClasses": [
                {
                    "id": "us_equity",
                    "label": "US Equity",
                    "expectedReturn": 0.07,
                    "volatility": 0.16,
                    "lambda": 0.35,
                }
            ],
            "horizonYears": 50,
            "paths": 1000,
            "seed": 42,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["currentRegime"] == "expansion"  # fake GROWTH → expansion
    regimes = ["expansion", "inflationary", "deflationary", "stagflation", "crisis"]
    tm = body["transitionMatrix"]
    assert set(tm) == set(regimes)
    for frm in regimes:
        assert set(tm[frm]) == set(regimes)
        assert abs(sum(tm[frm].values()) - 1.0) < 1e-9  # rows sum to 1
    assert body["pathCacheKey"] == "emf-v1-42"  # encodes the seed
    assert body["seedUsed"] == 42


def test_regime_return_generator_requires_lambda() -> None:
    r = _client().post(
        "/api/planning/tools/regime_return_generator",
        json={
            "assetClasses": [
                {
                    "id": "us_equity",
                    "label": "US Equity",
                    "expectedReturn": 0.07,
                    "volatility": 0.16,
                }
            ],
            "horizonYears": 50,
        },
    )
    assert r.status_code == 400
    assert "lambda" in r.text


def test_tax_aware_withdrawal_happy_path() -> None:
    r = _client().post(
        "/api/planning/tools/tax_aware_withdrawal",
        json={
            "contractVersion": "0.1.0",
            "year": 2026,
            "filingStatus": "married_joint",
            "accounts": [
                {"type": "taxable", "balance": 200000, "allocation": {"us_equity": 1.0}},
                {"type": "traditional", "balance": 800000, "allocation": {"us_equity": 1.0}},
            ],
            "grossNeed": 120000,
            "age": 65,
            "otherTaxableIncome": 0,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["withdrawals"][0]["type"] == "taxable"
    assert "totalTax" in body and "effectiveRate" in body and body["rmdSatisfied"] is True


def test_tax_aware_withdrawal_accepts_birth_year_policy() -> None:
    r = _client().post(
        "/api/planning/tools/tax_aware_withdrawal",
        json={
            "contractVersion": "0.1.0",
            "year": 2026,
            "filingStatus": "single",
            "accounts": [
                {"type": "traditional", "balance": 1_000_000, "allocation": {"x": 1.0}},
                {"type": "taxable", "balance": 500_000, "allocation": {"x": 1.0}},
            ],
            "grossNeed": 10_000,
            "age": 73,
            "birthYear": 1960,
            "otherTaxableIncome": 0,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["rmdStartAge"] == 75
    assert body["withdrawals"][0]["type"] == "taxable"
    assert body["withdrawals"][0]["gross"] == 10_000


def test_tax_aware_withdrawal_infeasible_returns_422() -> None:
    r = _client().post(
        "/api/planning/tools/tax_aware_withdrawal",
        json={
            "year": 2026,
            "filingStatus": "single",
            "accounts": [{"type": "roth", "balance": 1000, "allocation": {"x": 1.0}}],
            "grossNeed": 50000,
            "age": 65,
        },
    )
    assert r.status_code == 422
    assert "insufficient" in r.text.lower()


def test_correlation_matrix_happy_path() -> None:
    r = _client().post(
        "/api/planning/tools/correlation_matrix",
        json={
            "contractVersion": "0.1.0",
            "assetClassIds": ["us_equity", "us_bonds"],
            "lookbackDays": 1260,
            "shrinkage": True,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    matrix = body["matrix"]
    assert matrix["us_equity"]["us_equity"] == 1.0
    assert matrix["us_bonds"]["us_bonds"] == 1.0
    assert matrix["us_equity"]["us_bonds"] == matrix["us_bonds"]["us_equity"]  # symmetric
    assert -1.0 <= matrix["us_equity"]["us_bonds"] <= 1.0
    assert body["asOf"] == "2026-01-12"  # latest aligned date


def test_correlation_matrix_unknown_asset_422() -> None:
    r = _client().post(
        "/api/planning/tools/correlation_matrix",
        json={"assetClassIds": ["unobtanium"], "shrinkage": False},
    )
    assert r.status_code == 422
    assert "no return series available" in r.text


def test_correlation_matrix_bad_lookback_400() -> None:
    r = _client().post(
        "/api/planning/tools/correlation_matrix",
        json={"assetClassIds": ["us_equity"], "lookbackDays": 5},
    )
    assert r.status_code == 400
    assert "lookbackDays" in r.text


def test_unknown_tool_returns_404() -> None:
    r = _client().post("/api/planning/tools/not_a_real_planning_tool", json=_GLIDE)
    assert r.status_code == 404
    assert "unknown tool" in r.text


def test_identity_field_rejected_400() -> None:
    r = _client().post("/api/planning/tools/glide_path", json={**_GLIDE, "email": "a@b.com"})
    assert r.status_code == 400
    assert "identity" in r.text.lower()


_ROTH: dict[str, Any] = {
    "contractVersion": "0.1.0",
    "currentTaxableIncome": 100_000,
    "filingStatus": "single",
    "conversionAmount": 10_000,
    "growthRate": 0.05,
    "years": 10,
    "retirementMarginalRate": 0.24,
    "taxesPaidFromConversion": True,
}


def test_roth_conversion_happy_path() -> None:
    r = _client().post("/api/planning/tools/roth_conversion", json=_ROTH)
    assert r.status_code == 200
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["conversionTax"] == 2_200.0  # 10k inside the 22% bracket
    assert body["effectiveConversionRate"] == 0.22
    assert body["rothSeed"] == 7_800.0
    # retirement rate (24%) > effective conversion rate (22%) -> converting wins
    assert body["netBenefit"] > 0


def test_roth_conversion_bad_filing_status_400() -> None:
    r = _client().post(
        "/api/planning/tools/roth_conversion", json={**_ROTH, "filingStatus": "martian"}
    )
    assert r.status_code == 400
    assert "filingStatus" in r.text


_SOR: dict[str, Any] = {
    "contractVersion": "0.1.0",
    "initialBalance": 100.0,
    "netSpendByYear": [50.0, 50.0],
    "annualReturns": [0.5, -0.4],
}


def test_sequence_of_returns_stress_happy_path() -> None:
    r = _client().post("/api/planning/tools/sequence_of_returns_stress", json=_SOR)
    assert r.status_code == 200
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    # worst-first depletes by year 1; best-first survives (see engine tests).
    assert body["worstFirst"] == {"terminalBalance": 0.0, "depletedYear": 1}
    assert body["bestFirst"]["depletedYear"] is None
    assert body["sequenceRiskGap"] > 0


def test_sequence_of_returns_stress_length_mismatch_400() -> None:
    r = _client().post(
        "/api/planning/tools/sequence_of_returns_stress",
        json={**_SOR, "annualReturns": [0.5]},
    )
    assert r.status_code == 400
    assert "same length" in r.text


def test_nested_identity_field_rejected_400() -> None:
    body = {**_GLIDE, "accounts": [{"type": "roth", "owner": {"firstName": "X"}}]}
    r = _client().post("/api/planning/tools/glide_path", json=body)
    assert r.status_code == 400
    assert "firstName" in r.text


def test_invalid_shape_returns_400() -> None:
    r = _client().post("/api/planning/tools/glide_path", json={**_GLIDE, "shape": "spiral"})
    assert r.status_code == 400
    assert "shape" in r.text


def test_missing_field_returns_400_naming_the_field() -> None:
    incomplete = {k: v for k, v in _GLIDE.items() if k != "horizonAge"}
    r = _client().post("/api/planning/tools/glide_path", json=incomplete)
    assert r.status_code == 400
    assert "horizonAge" in r.text


def test_invalid_age_order_returns_400() -> None:
    r = _client().post("/api/planning/tools/glide_path", json={**_GLIDE, "currentAge": 70})
    assert r.status_code == 400


def test_non_json_body_returns_400() -> None:
    r = _client().post(
        "/api/planning/tools/glide_path",
        content="not json",
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 400


def test_cors_preflight_returns_no_allow_headers() -> None:
    r = TestClient(create_app(market=_FakeMarket())).options(
        "/api/planning/tools/glide_path",
        headers={
            "Origin": "https://pwplan.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-pw-contract-version,x-pw-audit-id,x-pw-subject-ref",
        },
    )
    assert not any(name.lower().startswith("access-control-allow-") for name in r.headers)


def test_rmd_happy_path() -> None:
    r = _client().post(
        "/api/planning/tools/rmd", json={"contractVersion": "0.1.0", "age": 73, "balance": 500_000}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["applies"] is True
    assert body["distributionPeriod"] == 26.5
    assert body["rmdAmount"] == round(500_000 / 26.5, 2)
    assert body["rmdStartAgePolicyVersion"] == "secure2.0-goodfaith-73-per-89FR58644"


def test_rmd_accepts_birth_year_policy() -> None:
    r = _client().post(
        "/api/planning/tools/rmd",
        json={
            "contractVersion": "0.1.0",
            "age": 73,
            "balance": 500_000,
            "birthYear": 1960,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["rmdStartAge"] == 75
    assert body["applies"] is False
    assert body["rmdAmount"] == 0.0


@pytest.mark.parametrize("bad", ["Infinity", "-Infinity", "NaN"])
def test_rmd_non_finite_birth_year_400(bad: str) -> None:
    # Python's json accepts these tokens; a whole-number field must refuse
    # them with a 400, not let int() raise OverflowError into a 500.
    r = _client().post(
        "/api/planning/tools/rmd",
        content='{"contractVersion": "0.1.0", "age": 73, "balance": 500000, "birthYear": '
        + bad
        + "}",
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 400
    assert "birthYear" in r.text


@pytest.mark.parametrize("bad", ["Infinity", "-Infinity", "NaN"])
def test_rmd_non_finite_required_age_400(bad: str) -> None:
    # A required whole-number field must refuse non-finite JSON tokens with a
    # 400 naming the field, not an OverflowError 500 or an unnamed message.
    r = _client().post(
        "/api/planning/tools/rmd",
        content='{"contractVersion": "0.1.0", "age": ' + bad + ', "balance": 500000}',
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 400
    assert "age" in r.text


@pytest.mark.parametrize(("field", "bad"), [("year", "Infinity"), ("age", "NaN")])
def test_tax_aware_withdrawal_non_finite_whole_number_400(field: str, bad: str) -> None:
    body = {
        "contractVersion": "0.1.0",
        "year": 2026,
        "filingStatus": "married_joint",
        "accounts": [{"type": "taxable", "balance": 200000, "allocation": {"us_equity": 1.0}}],
        "grossNeed": 120000,
        "age": 65,
        "otherTaxableIncome": 0,
    }
    raw = json.dumps(body).replace(f'"{field}": {body[field]}', f'"{field}": {bad}')
    assert bad in raw
    r = _client().post(
        "/api/planning/tools/tax_aware_withdrawal",
        content=raw,
        headers={"content-type": "application/json"},
    )
    assert r.status_code == 400
    assert field in r.text


def test_rmd_negative_balance_400() -> None:
    r = _client().post(
        "/api/planning/tools/rmd", json={"contractVersion": "0.1.0", "age": 73, "balance": -1}
    )
    assert r.status_code == 400
    assert "balance" in r.text


def test_rmd_birth_year_as_age_is_refused() -> None:
    body = {"contractVersion": "0.1.0", "age": 1950, "balance": 3_000_000, "birthYear": 1950}
    r = _client().post("/api/planning/tools/rmd", json=body)
    assert r.status_code == 400
    assert "age must be at most 120" in r.text


def test_tax_bracket_headroom_happy_path() -> None:
    r = _client().post(
        "/api/planning/tools/tax_bracket_headroom",
        json={
            "contractVersion": "0.1.0",
            "taxableIncome": 100_000,
            "filingStatus": "single",
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["marginalRate"] == 0.22
    # 2026 single: taxable 83,900 = 100,000 - 16,100 std ded; 22% top 105,700;
    # room = 105,700 - 83,900 = 21,800
    assert body["roomToNextBracket"] == 21_800.0
    assert body["nextRate"] == 0.24


def test_tax_bracket_headroom_bad_filing_400() -> None:
    r = _client().post(
        "/api/planning/tools/tax_bracket_headroom",
        json={"contractVersion": "0.1.0", "taxableIncome": 100_000, "filingStatus": "x"},
    )
    assert r.status_code == 400
    assert "filingStatus" in r.text


def test_social_security_claiming_happy_path() -> None:
    r = _client().post(
        "/api/planning/tools/social_security_claiming",
        json={"contractVersion": "0.1.0", "piaMonthly": 2_000, "fraAge": 67},
    )
    assert r.status_code == 200
    body = r.json()
    by_age = {row["claimAge"]: row for row in body["byClaimAge"]}
    assert by_age[62]["monthlyBenefit"] == 1_400.0
    assert by_age[70]["monthlyBenefit"] == 2_480.0
    assert len(body["breakevens"]) == 3


def test_social_security_bad_pia_400() -> None:
    r = _client().post(
        "/api/planning/tools/social_security_claiming",
        json={"contractVersion": "0.1.0", "piaMonthly": 0},
    )
    assert r.status_code == 400
    assert "positive" in r.text


def test_regime_conditioned_swr_uses_live_regime() -> None:
    r = _client().post(
        "/api/planning/tools/regime_conditioned_swr",
        json={"contractVersion": "0.1.0", "baseSwr": 0.04, "portfolioBalance": 1_000_000},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["regime"]  # a generic regime label from the live engine
    assert 0 < body["adjustedSwr"] < 1
    assert body["firstYearWithdrawal"] == round(1_000_000 * body["adjustedSwr"], 2)


def test_regime_conditioned_swr_bad_base_400() -> None:
    r = _client().post(
        "/api/planning/tools/regime_conditioned_swr",
        json={"contractVersion": "0.1.0", "baseSwr": 1.5},
    )
    assert r.status_code == 400
    assert "base_swr" in r.text


_XRAY: dict[str, Any] = {
    "contractVersion": "0.1.0",
    "assetClasses": [
        {
            "id": "us_equity",
            "label": "US Equity",
            "expectedReturn": 0.07,
            "volatility": 0.16,
            "lambda": 0.35,
        },
        {
            "id": "us_bonds",
            "label": "US Bonds",
            "expectedReturn": 0.03,
            "volatility": 0.05,
            "lambda": 0.10,
        },
    ],
    "accounts": [
        {
            "type": "traditional",
            "balance": 700000,
            "allocation": {"us_equity": 0.65, "us_bonds": 0.35},
        },
        {"type": "roth", "balance": 300000, "allocation": {"us_equity": 0.65, "us_bonds": 0.35}},
    ],
}


def test_portfolio_xray_happy_path() -> None:
    r = _client().post("/api/planning/tools/portfolio_xray", json=_XRAY)
    assert r.status_code == 200
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["regime"]  # live regime injected by the tool
    assert body["concentration"]["maxWeightAsset"] == "us_equity"
    assert body["accountMix"] == {"taxable": 0.0, "traditional": 0.7, "roth": 0.3}
    ids = {f["id"] for f in body["findings"]}
    assert {"concentration", "regime_sensitivity", "tax_location", "growth_posture"} <= ids


def test_portfolio_xray_bad_allocation_400() -> None:
    bad = {
        **_XRAY,
        "accounts": [
            {"type": "roth", "balance": 1000, "allocation": {"us_equity": 0.5, "us_bonds": 0.4}}
        ],
    }
    r = _client().post("/api/planning/tools/portfolio_xray", json=bad)
    assert r.status_code == 400
    assert "sums to" in r.text


def test_fire_happy_path() -> None:
    r = _client().post(
        "/api/planning/tools/fire",
        json={
            "contractVersion": "0.1.0",
            "currentAge": 40,
            "retirementAge": 65,
            "currentBalance": 300000,
            "annualContribution": 30000,
            "growthRate": 0.05,
            "annualSpend": 80000,
            "swr": 0.04,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["fireNumber"] == 2_000_000.0  # 80k / 0.04
    assert isinstance(body["coastReached"], bool)
    assert body["fireAge"] is None or body["fireAge"] >= 40


def test_fire_bad_swr_400() -> None:
    r = _client().post(
        "/api/planning/tools/fire",
        json={
            "contractVersion": "0.1.0",
            "currentAge": 40,
            "retirementAge": 65,
            "currentBalance": 300000,
            "annualContribution": 30000,
            "growthRate": 0.05,
            "annualSpend": 80000,
            "swr": 1.5,
        },
    )
    assert r.status_code == 400
    assert "swr" in r.text


def test_risk_metrics_happy_path() -> None:
    r = _client().post(
        "/api/planning/tools/risk_metrics",
        json={
            "contractVersion": "0.1.0",
            "returns": [0.12, -0.08, 0.15, -0.03, 0.06],
            "riskFreeRate": 0.02,
            "periodsPerYear": 1,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["periods"] == 5
    assert body["maxDrawdown"] <= 0.0
    assert body["valueAtRisk95"] >= 0.0


def test_risk_metrics_too_few_returns_400() -> None:
    r = _client().post(
        "/api/planning/tools/risk_metrics",
        json={"contractVersion": "0.1.0", "returns": [0.1]},
    )
    assert r.status_code == 400
    assert "at least 2" in r.text


_PERFORMANCE: dict[str, Any] = {
    "contractVersion": "0.1.0",
    "twrPeriods": [
        {"startValue": 100000, "endValue": 110000, "netExternalFlow": 0},
        {"startValue": 110000, "endValue": 220000, "netExternalFlow": 90000},
    ],
    "mwrFlows": [
        {"tYears": 0, "amount": -100000},
        {"tYears": 0.5, "amount": -90000},
    ],
    "terminalValue": 220000,
    "terminalTimeYears": 1,
    "grossReturns": [0.08, -0.02, 0.05],
    "feeRates": [0.002, 0.002, 0.002],
    "portfolioReturns": [0.08, -0.02, 0.05],
    "benchmarkReturns": [0.07, -0.01, 0.04],
    "periodsPerYear": 12,
}


def test_performance_analysis_happy_path() -> None:
    r = _client().post("/api/planning/tools/performance_analysis", json=_PERFORMANCE)
    assert r.status_code == 200
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["timeWeighted"]["cumulativeReturn"] == 0.21
    assert body["moneyWeighted"]["method"] == "bracketed_newton_bisection"
    assert body["feeDrag"]["cumulativeFeeDrag"] < 0.0
    assert body["benchmarkRelative"]["periods"] == 3


def test_performance_analysis_rejects_partial_fee_drag() -> None:
    r = _client().post(
        "/api/planning/tools/performance_analysis",
        json={"contractVersion": "0.1.0", "grossReturns": [0.1, 0.2]},
    )
    assert r.status_code == 400
    assert "fee_rates" in r.text


_REBALANCE: dict[str, Any] = {
    "contractVersion": "0.1.0",
    "assetClasses": [
        {"id": "us_equity", "label": "US Equity", "expectedReturn": 0.07, "volatility": 0.16},
        {"id": "us_bonds", "label": "US Bonds", "expectedReturn": 0.03, "volatility": 0.05},
    ],
    "accounts": [
        {"type": "taxable", "balance": 100000, "allocation": {"us_equity": 0.7, "us_bonds": 0.3}},
    ],
    "targetWeights": {"us_equity": 0.6, "us_bonds": 0.4},
}


def test_rebalance_happy_path() -> None:
    r = _client().post("/api/planning/tools/rebalance", json=_REBALANCE)
    assert r.status_code == 200
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["totalValue"] == 100000.0
    rows = {row["id"]: row for row in body["perAsset"]}
    # 70% equity drifting to a 60% target -> sell 10k equity, buy 10k bonds.
    assert rows["us_equity"]["tradeAmount"] == -10000.0
    assert rows["us_bonds"]["tradeAmount"] == 10000.0
    assert body["turnover"] == 10000.0


def test_rebalance_targets_must_sum_to_one_400() -> None:
    bad = {**_REBALANCE, "targetWeights": {"us_equity": 0.6, "us_bonds": 0.3}}
    r = _client().post("/api/planning/tools/rebalance", json=bad)
    assert r.status_code == 400
    assert "sum to 1" in r.text


# --- composite Roth/IRMAA tools (PlanningContract v1.0.0) ------------------

_ROTH_CONTRACT: dict[str, Any] = {
    "case_id": "gw-case-1",
    "tax_year": 2026,
    "filing_status": "mfj",
    "state_code": "PA",
    "birth_years": [1962, 1963],
    "medicare_enrolled": 2,
    "income_ex_conversion": {
        "pension": 30_000,
        "social_security_gross": 48_000,
        "taxable_interest": 5_000,
        "tax_exempt_interest": 8_000,
        "ordinary_dividends": 12_000,
        "qualified_dividends": 9_000,
        "long_term_gains": 10_000,
    },
    "accounts": {
        "trad_ira_aggregate": 1_400_000,
        "nondeductible_basis": 0,
        "roth_balance": 200_000,
        "taxable_liquidity": 250_000,
    },
    "intent": {"target_rule": "fill_to_irmaa_tier", "years": [2026, 2027]},
}


def test_analyze_roth_conversion_gateway() -> None:
    r = _client().post(
        "/api/planning/tools/analyze_roth_conversion", json={"contract": _ROTH_CONTRACT}
    )
    assert r.status_code == 200, _response_text(r)
    body = r.json()
    assert body["contract_version"] == "1.1.0"
    assert len(body["years"]) == 2
    y0 = body["years"][0]
    assert y0["binding_constraint"] == "irmaa"
    assert y0["recommended_amount"] > 0
    # reference tables were used (no caller injection) -> snapshot says so.
    assert body["snapshot"]["irmaa_table_source"] == "engine_reference"
    assert "Federal tax table version: federal-income-tax-reference-2026-v2." in body["assumptions"]
    assert (
        "IRMAA table version: irmaa-reference-2027-married_joint-illustrative-v1."
        in body["assumptions"]
    )
    assert body["disclaimer"]  # disclaimer attached


def test_sequence_conversions_gateway() -> None:
    r = _client().post(
        "/api/planning/tools/sequence_conversions", json={"contract": _ROTH_CONTRACT}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["recommended_by_year"]) == 2
    assert body["total_recommended"] > 0
    assert body["bracketTableYear"] == 2026
    assert body["bracketTableVersion"] == "federal-income-tax-reference-2026-v2"
    assert body["irmaaTableVersion"] == "irmaa-reference-2027-married_joint-illustrative-v1"


def test_irmaa_headroom_gateway() -> None:
    r = _client().post(
        "/api/planning/tools/irmaa_headroom",
        json={
            "filing_status": "mfj",
            "target_premium_year": 2028,
            "magi_ex_conversion": 150_000,
            "per_person": 2,
            "inflation": 0.03,
            "buffer": 5_000,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["target_premium_year"] == 2028
    assert body["tiers_source_year"] == 2027
    assert "irmaa_safe_headroom" in body


def test_new_tools_are_listed() -> None:
    tools = _client().get("/api/planning/tools").json()["tools"]
    assert "analyze_roth_conversion" in tools
    assert "sequence_conversions" in tools
    assert "irmaa_headroom" in tools


def test_analyze_rejects_identity_in_contract() -> None:
    bad = {"contract": {**_ROTH_CONTRACT, "ssn": "123-45-6789"}}
    r = _client().post("/api/planning/tools/analyze_roth_conversion", json=bad)
    assert r.status_code == 400
    assert "identity" in r.text.lower()


def test_analyze_caller_injected_state_rule_is_flagged() -> None:
    body = {
        "contract": _ROTH_CONTRACT,
        "state_rule": {"state_code": "PA", "treatment": "flat", "rate": 0.05},
    }
    r = _client().post("/api/planning/tools/analyze_roth_conversion", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["snapshot"]["state_rule_source"] == "caller_provided"


def test_analyze_goals_happy_path() -> None:
    payload = {
        "contractVersion": "0.1.0",
        "goals": [
            {
                "id": "college-1",
                "kind": "education",
                "priority": 1,
                "targetAmount": 200_000,
                "yearsToGoal": 10,
                "currentAssets": 40_000,
                "monthlyContribution": 500,
                "fundingYears": 4,
                "inflationRate": 0.05,
                "expectedReturn": 0.06,
            },
            {
                "id": "home-1",
                "kind": "home",
                "priority": 2,
                "targetAmount": 150_000,
                "yearsToGoal": 5,
            },
        ],
        "sharedFundingPool": {"currentAssets": 50_000, "monthlyContribution": 250},
    }
    r = _client().post("/api/planning/tools/analyze_goals", json=payload)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    assert len(body["goals"]) == 2
    first = body["goals"][0]
    assert first["id"] == "college-1"  # opaque id echoed; no label in the contract
    assert first["priority"] == 1
    assert first["fundingYears"] == 4
    assert 0.0 <= first["fundedPct"] <= 100.0
    assert first["status"] in {"funded", "on_track", "underfunded"}
    assert body["aggregate"]["goalCount"] == 2
    assert 0.0 <= body["aggregate"]["overallFundedPct"] <= 100.0
    assert body["priorityAllocation"]["mode"] == "priority_ordered_shared_pool"
    assert body["priorityAllocation"]["order"][0] == {
        "id": "college-1",
        "priority": 1,
        "inputOrder": 0,
    }
    assert body["priorityAllocation"]["summary"]["goalCount"] == 2


def test_analyze_goals_bad_target_400() -> None:
    r = _client().post(
        "/api/planning/tools/analyze_goals",
        json={
            "contractVersion": "0.1.0",
            "goals": [{"id": "g", "targetAmount": -1, "yearsToGoal": 5}],
        },
    )
    assert r.status_code == 400
    assert "target_amount" in r.text


def test_analyze_goals_empty_list_400() -> None:
    r = _client().post(
        "/api/planning/tools/analyze_goals",
        json={"contractVersion": "0.1.0", "goals": []},
    )
    assert r.status_code == 400


def test_project_cash_flow_happy_path() -> None:
    payload = {
        "contractVersion": "0.1.0",
        "currentAge": 45,
        "retirementAge": 65,
        "terminalAge": 90,
        "currentIncome": 180_000,
        "currentExpenses": 90_000,
        "currentPortfolio": 600_000,
        "filingStatus": "married_joint",
        "retirementIncome": 45_000,
        "currentLiabilities": 250_000,
        "baseYear": 2026,
    }
    response = _call_gateway_tool("project_cash_flow", payload)
    assert isinstance(response, JSONResponse)
    body = _response_json(response)
    assert body["contractVersion"] == CONTRACT_VERSION
    assert len(body["years"]) == 90 - 45 + 1
    first = body["years"][0]
    assert first["age"] == 45
    assert first["year"] == 2026
    assert first["phase"] == "accumulation"
    assert body["aggregate"]["startingNetWorth"] == 600_000 - 250_000
    assert 0.0 <= body["lifetimeTax"]["effectiveRate"] <= 1.0
    assert body["assumptions"]["filingStatus"] == "married_joint"


def test_project_cash_flow_ltc_shock_adds_explicit_expense_rows() -> None:
    payload = {
        "contractVersion": "0.1.0",
        "filingStatus": "married_joint",
        "currentAge": 78,
        "retirementAge": 65,
        "terminalAge": 84,
        "currentIncome": 0,
        "currentExpenses": 80_000,
        "currentPortfolio": 700_000,
        "retirementIncome": 40_000,
        "expectedReturn": 0.03,
        "expenseInflationRate": 0.02,
        "healthcareInflationRate": 0.04,
        "ltcShock": {
            "onsetAge": 80,
            "annualCost": 100_000,
            "durationYears": 3,
        },
    }
    response = _call_gateway_tool("project_cash_flow", payload)
    assert isinstance(response, JSONResponse)
    body = _response_json(response)

    shock_rows = [row for row in body["years"] if row.get("ltcShockExpense", 0) > 0]
    assert [row["age"] for row in shock_rows] == [80, 81, 82]
    assert shock_rows[0]["baseExpenses"] < shock_rows[0]["expenses"]
    assert (
        body["aggregate"]["lifetimeLtcShockCost"]
        == body["assumptions"]["ltcShock"]["nominalTotalCost"]
    )
    assert body["assumptions"]["ltcShock"]["costInflation"] == 0.04


def test_project_cash_flow_ltc_shock_supports_late_age_horizon() -> None:
    payload = {
        "contractVersion": "0.1.0",
        "filingStatus": "married_joint",
        "currentAge": 120,
        "retirementAge": 65,
        "terminalAge": 125,
        "currentIncome": 0,
        "currentExpenses": 40_000,
        "currentPortfolio": 300_000,
        "retirementIncome": 20_000,
        "ltcShock": {
            "onsetAge": 121,
            "annualCost": 50_000,
            "durationYears": 2,
            "costInflation": 0.03,
        },
    }

    body = _call_gateway_tool("project_cash_flow", payload)
    assert isinstance(body, JSONResponse)
    payload_body = _response_json(body)

    shock_rows = [row for row in payload_body["years"] if row.get("ltcShockExpense", 0) > 0]
    assert [row["age"] for row in shock_rows] == [121, 122]


def test_project_cash_flow_ltc_shock_rejects_private_nested_fields() -> None:
    response = _call_gateway_tool(
        "project_cash_flow",
        {
            "contractVersion": "0.1.0",
            "filingStatus": "married_joint",
            "currentAge": 78,
            "retirementAge": 65,
            "terminalAge": 84,
            "currentIncome": 0,
            "currentExpenses": 80_000,
            "currentPortfolio": 700_000,
            "retirementIncome": 40_000,
            "ltcShock": {
                "onsetAge": 80,
                "annualCost": 100_000,
                "durationYears": 3,
                "providerName": "Example Facility",
            },
        },
    )

    assert isinstance(response, PlainTextResponse)
    assert response.status_code == 400
    assert "ltcShock only accepts" in _response_text(response)


def test_project_cash_flow_account_balances_gateway() -> None:
    payload = {
        "contractVersion": "0.1.0",
        "currentAge": 70,
        "retirementAge": 65,
        "terminalAge": 72,
        "currentIncome": 0,
        "currentExpenses": 70_000,
        "retirementIncome": 20_000,
        "filingStatus": "single",
        "accountBalances": {"taxable": 25_000, "traditional": 175_000, "roth": 0},
        "accountReturns": {"taxable": 0.03, "traditional": 0.03, "roth": 0.03},
        "earlyWithdrawalPenaltyRate": 0,
    }
    response = _call_gateway_tool("project_cash_flow", payload)
    assert isinstance(response, JSONResponse)
    body = _response_json(response)

    assert body["aggregate"]["startingPortfolio"] == 200_000
    assert body["aggregate"]["startingAccountBalances"]["taxable"] == 25_000
    first = body["years"][0]
    assert first["withdrawalsByAccount"]["taxable"] == pytest.approx(25_000.0)
    assert first["withdrawalsByAccount"]["traditional"] > 0.0
    assert first["accountBalances"]["taxable"] == pytest.approx(0.0)
    assert body["assumptions"]["withdrawalOrder"] == ["taxable", "traditional", "roth"]


def test_project_cash_flow_birth_year_forces_rmds_through_the_gateway() -> None:
    payload = {
        "contractVersion": "0.1.0",
        "currentAge": 75,
        "retirementAge": 65,
        "terminalAge": 76,
        "currentIncome": 0,
        "currentExpenses": 60_000,
        "retirementIncome": 80_000,
        "filingStatus": "married_joint",
        "accountBalances": {"taxable": 500_000, "traditional": 1_000_000, "roth": 0},
        "accountReturns": {"taxable": 0.0, "traditional": 0.0, "roth": 0.0},
        "birthYear": 1951,
        "baseYear": 2026,
    }
    response = _call_gateway_tool("project_cash_flow", payload)
    assert isinstance(response, JSONResponse)
    body = _response_json(response)
    assert body["years"][0]["requiredMinimumDistribution"] == round(1_000_000 / 24.6, 2)
    assert body["assumptions"]["rmdStartAge"] == 73


def test_project_cash_flow_bad_horizon_400() -> None:
    response = _call_gateway_tool(
        "project_cash_flow",
        {
            "contractVersion": "0.1.0",
            "filingStatus": "married_joint",
            "currentAge": 60,
            "retirementAge": 65,
            "terminalAge": 55,
            "currentIncome": 100_000,
            "currentExpenses": 50_000,
            "currentPortfolio": 100_000,
        },
    )
    assert response.status_code == 400
    assert "terminal_age" in _response_text(response)


@pytest.mark.parametrize(
    ("tool", "field"),
    [
        ("project_cash_flow", "filingStatus"),
        ("income_layering", "filingStatus"),
        ("irmaa_headroom", "filing_status"),
    ],
)
def test_missing_filing_status_400(tool: str, field: str) -> None:
    bodies: dict[str, dict[str, Any]] = {
        "project_cash_flow": {
            "currentAge": 40,
            "retirementAge": 65,
            "terminalAge": 90,
            "currentIncome": 100_000,
            "currentExpenses": 50_000,
            "currentPortfolio": 100_000,
        },
        "income_layering": {"currentAge": 65, "terminalAge": 66, "spendingTarget": 60_000},
        "irmaa_headroom": {
            "target_premium_year": 2028,
            "magi_ex_conversion": 90_000,
            "per_person": 1,
            "inflation": 0.02,
            "buffer": 5_000,
        },
    }
    response = _call_gateway_tool(tool, bodies[tool])
    assert response.status_code == 400
    assert field in _response_text(response)


def test_project_cash_flow_bad_filing_status_400() -> None:
    response = _call_gateway_tool(
        "project_cash_flow",
        {
            "contractVersion": "0.1.0",
            "currentAge": 40,
            "retirementAge": 65,
            "terminalAge": 90,
            "currentIncome": 100_000,
            "currentExpenses": 50_000,
            "currentPortfolio": 100_000,
            "filingStatus": "joint",
        },
    )
    assert response.status_code == 400
    assert "filingStatus must be one of" in _response_text(response)


def test_cashflow_planning_bridge_gateway() -> None:
    r = _call_gateway_tool(
        "cashflow_planning_bridge",
        {
            "contractVersion": "0.1.0",
            "monthsAnalyzed": 6,
            "averageMonthlySpending": 8_000,
            "essentialMonthlySpending": 5_000,
            "lifestyleMonthlySpending": 3_000,
            "averageMonthlyIncome": 12_000,
            "averageMonthlySavings": 4_000,
            "currentCashReserve": 25_000,
            "targetCashReserveMonths": 6,
            "oneTimeExpenseAdjustment": 500,
            "spendingVolatility": "high",
        },
    )
    assert r.status_code == 200, r.text
    assert isinstance(r, JSONResponse)
    body = _response_json(r)
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["normalizedAnnualSpend"] == 90_000.0
    assert body["cashReserveGap"] == 5_000.0
    assert "spending_volatility_high" in body["planningWarnings"]
    assert "project_cash_flow" in body["recommendedNextTools"]
    assert body["disclaimer"]


def test_cashflow_planning_bridge_bad_volatility_400() -> None:
    r = _call_gateway_tool(
        "cashflow_planning_bridge",
        {
            "monthsAnalyzed": 6,
            "averageMonthlySpending": 8_000,
            "essentialMonthlySpending": 5_000,
            "lifestyleMonthlySpending": 3_000,
            "averageMonthlyIncome": 12_000,
            "averageMonthlySavings": 4_000,
            "currentCashReserve": 25_000,
            "targetCashReserveMonths": 6,
            "spendingVolatility": "extreme",
        },
    )
    assert r.status_code == 400
    assert "spending_volatility" in _response_text(r)


_ALM_INPUTS = {
    "liquidReserves": "45000.25",
    "monthlyFixedObligations": 5000,
    "monthlyPrimaryEarnedIncome": 9000.75,
    "monthlyOtherEarnedIncome": 0,
    "monthlyPassiveIncome": "1000",
    "monthlyFlexibleSpending": 500,
    "shockFraction": 0.33,
}


def test_household_alm_snapshot_gateway() -> None:
    response = _call_gateway_tool("household_alm_snapshot", _ALM_INPUTS)
    assert isinstance(response, JSONResponse)
    body = _response_json(response)
    expected = household_alm_snapshot(
        liquid_reserves="45000.25",
        monthly_fixed_obligations=5000,
        monthly_primary_earned_income="9000.75",
        monthly_other_earned_income=0,
        monthly_passive_income="1000",
        monthly_flexible_spending=500,
        shock_fraction="0.33",
    )
    assert body == {**expected, "contractVersion": "0.1.0"}
    schema = household_alm_snapshot_result_schema()
    assert schema["$id"].endswith("-0.1.0.json")
    jsonschema.validate(body, schema)


def test_household_alm_snapshot_accepts_explicit_zeros() -> None:
    response = _call_gateway_tool("household_alm_snapshot", dict.fromkeys(_ALM_INPUTS, 0))
    assert isinstance(response, JSONResponse)
    assert _response_json(response)["incomeShock"]["shockFraction"] == "0.0000"


@pytest.mark.parametrize("field", _ALM_INPUTS)
def test_household_alm_snapshot_requires_stated_inputs(field: str) -> None:
    inputs = _ALM_INPUTS.copy()
    del inputs[field]
    for payload in (inputs, {**inputs, field: None}, {**inputs, field: " "}):
        response = _call_gateway_tool("household_alm_snapshot", payload)
        assert response.status_code == 400
        assert field in _response_text(response)


@pytest.mark.parametrize(
    "override",
    [
        {"unexpected": 0},
        {"name": ""},
        {"shockFraction": 1.1},
        {"liquidReserves": -1},
        {"monthlyPassiveIncome": True},
        {"monthlyOtherEarnedIncome": "NaN"},
        {"monthlyFlexibleSpending": "Infinity"},
        {"liquidReserves": float("inf")},
        {"shockFraction": float("nan")},
    ],
)
def test_household_alm_snapshot_rejects_invalid_input(override: dict[str, Any]) -> None:
    response = _call_gateway_tool("household_alm_snapshot", {**_ALM_INPUTS, **override})
    assert response.status_code == 400


def test_cash_reserve_analysis_gateway() -> None:
    r = _call_gateway_tool(
        "cash_reserve_analysis",
        {
            "monthlyEssentialSpending": 5_000,
            "monthlyTotalSpending": 8_000,
            "currentCashReserve": 35_000,
            "targetMonths": 6,
            "secondaryTargetMonths": 6,
        },
    )
    assert r.status_code == 200, _response_text(r)
    assert isinstance(r, JSONResponse)
    body = _response_json(r)
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["targetReserve"] == 30_000.0
    assert body["gapToSecondaryTarget"] == 13_000.0
    assert body["status"] == "on_track"


def test_cash_reserve_analysis_malformed_input_400() -> None:
    r = _call_gateway_tool(
        "cash_reserve_analysis",
        {
            "monthlyEssentialSpending": 5_000,
            "monthlyTotalSpending": 4_000,
            "currentCashReserve": 35_000,
            "targetMonths": 6,
        },
    )
    assert r.status_code == 400
    assert "monthly_total_spending" in _response_text(r)


def test_budget_pacing_projection_gateway() -> None:
    r = _call_gateway_tool(
        "budget_pacing_projection",
        {
            "monthDay": 15,
            "daysInMonth": 30,
            "monthToDateSpending": 2_700,
            "monthlyBudget": 5_000,
            "recurringRemaining": 250,
            "knownOneTimeRemaining": 125,
        },
    )
    assert r.status_code == 200, _response_text(r)
    assert isinstance(r, JSONResponse)
    body = _response_json(r)
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["projectedMonthEndSpending"] == 5_775.0
    assert body["pacingStatus"] == "over"
    assert body["warningLevel"] == "alert"
    assert "not yet included" in body["assumptions"]["recurringRemainingBasis"]


def test_budget_pacing_projection_invalid_date_400() -> None:
    r = _call_gateway_tool(
        "budget_pacing_projection",
        {
            "monthDay": 31,
            "daysInMonth": 30,
            "monthToDateSpending": 2_700,
            "monthlyBudget": 5_000,
        },
    )
    assert r.status_code == 400
    assert "month_day" in _response_text(r)


@pytest.mark.parametrize(
    ("tool_id", "payload"),
    [
        (
            "cashflow_planning_bridge",
            {
                "monthsAnalyzed": 6,
                "averageMonthlySpending": 8_000,
                "essentialMonthlySpending": 5_000,
                "lifestyleMonthlySpending": 3_000,
                "averageMonthlyIncome": 12_000,
                "averageMonthlySavings": 4_000,
                "currentCashReserve": 25_000,
                "targetCashReserveMonths": 6,
            },
        ),
        (
            "cash_reserve_analysis",
            {
                "monthlyEssentialSpending": 5_000,
                "monthlyTotalSpending": 8_000,
                "currentCashReserve": 35_000,
                "targetMonths": 6,
            },
        ),
        (
            "budget_pacing_projection",
            {
                "monthDay": 15,
                "daysInMonth": 30,
                "monthToDateSpending": 2_700,
                "monthlyBudget": 5_000,
            },
        ),
    ],
)
def test_cashflow_bridge_tools_reject_identity_keys(tool_id: str, payload: dict[str, Any]) -> None:
    r = _call_gateway_tool(tool_id, {**payload, "email": "client@example.com"})
    assert r.status_code == 400
    assert "identity" in _response_text(r).lower()


# ── solve_goal (multi-variable goal solver) ──────────────────────────────────

# A lean base body (fewer paths, deterministic MVN model) so the ~14-iteration
# search stays fast. Seed is pinned by the tool when omitted.
_SOLVE_BASE: dict[str, Any] = {
    "contractVersion": "0.1.0",
    "currentAge": 45,
    "retirementAge": 65,
    "horizonAge": 95,
    "accounts": [
        {
            "type": "traditional",
            "balance": 1_200_000,
            "allocation": {"us_equity": 0.6, "us_bonds": 0.4},
        },
        {"type": "roth", "balance": 300_000, "allocation": {"us_equity": 0.8, "us_bonds": 0.2}},
    ],
    "assetClasses": [
        {"id": "us_equity", "expectedReturn": 0.07, "volatility": 0.16, "lambda": 0.35},
        {"id": "us_bonds", "expectedReturn": 0.03, "volatility": 0.05, "lambda": 0.10},
    ],
    "correlations": None,
    "annualSpend": 120_000,
    "spendColaRate": 0.025,
    "guaranteedIncome": [
        {"label": "Social Security", "annualAmount": 42_000, "startAge": 67, "colaRate": 0.02}
    ],
    "returnModel": "multivariate_normal",
    "paths": 800,
}


def _solve(**overrides: Any) -> dict[str, Any]:
    return _monte_carlo_free_client_solve({**_SOLVE_BASE, **overrides})


def _monte_carlo_free_client_solve(body: dict[str, Any]) -> dict[str, Any]:
    r = _client().post("/api/planning/tools/solve_goal", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_solve_goal_annual_spend_end_to_end() -> None:
    body = _solve(solveFor="annual_spend", targetSuccess=0.80)
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["disclaimer"]  # gateway attaches the MC disclaimer
    assert body["solveFor"] == "annual_spend"
    assert body["targetSuccess"] == 0.80
    assert isinstance(body["feasible"], bool)
    assert body["direction"] == "decreasing"
    assert body["seedUsed"] == 4242421  # the pinned solve seed
    assert body["bounds"]["min"] <= body["solvedValue"] <= body["bounds"]["max"]
    assert 0.0 <= body["achievedSuccess"] <= 1.0
    assert body["pathsSearch"] == 800
    assert body["pathsConfirm"] == 800
    assert set(body["terminalValues"]) == {"p10", "p25", "p50", "p75", "p90"}


def test_solve_goal_success_curve_is_monotone_for_spend() -> None:
    body = _solve(solveFor="annual_spend", targetSuccess=0.75)
    curve = body["successCurve"]
    assert len(curve) >= 2
    xs = [pt["x"] for pt in curve]
    assert xs == sorted(xs)  # sorted by the variable
    probs = [pt["successProbability"] for pt in curve]
    assert probs == sorted(probs, reverse=True)  # spend up -> success down (non-increasing)
    assert all(0.0 <= p <= 1.0 for p in probs)


def test_solve_goal_retirement_age_returns_integer() -> None:
    body = _solve(solveFor="retirement_age", targetSuccess=0.80)
    assert body["direction"] == "increasing"
    assert isinstance(body["solvedValue"], int)
    assert 45 <= body["solvedValue"] <= 95
    assert all(isinstance(pt["x"], int) for pt in body["successCurve"])


def test_solve_goal_contribution_labels_inflow_method() -> None:
    body = _solve(solveFor="annual_contribution", targetSuccess=0.80)
    assert body["direction"] == "increasing"
    assert body["savingsMethod"] == "net_spend_inflow"  # exact in-engine run, not an approximation
    assert body["solvedValue"] >= 0.0


def test_solve_goal_initial_savings_increasing() -> None:
    body = _solve(solveFor="initial_savings", targetSuccess=0.80)
    assert body["direction"] == "increasing"
    assert body["solvedValue"] >= 0.0


def test_solve_goal_savings_rate_requires_income() -> None:
    with pytest.raises(PlanningInputError, match="annualIncome"):
        _solve_goal_tool(
            {**_SOLVE_BASE, "solveFor": "savings_rate", "targetSuccess": 0.80},
            _FakeMarket(),
            _FakeRegimeEngine(),
        )
    # with a positive income it solves a rate in [0, 1]
    body = _solve(solveFor="savings_rate", targetSuccess=0.80, annualIncome=200_000)
    assert body["savingsMethod"] == "net_spend_inflow"
    assert 0.0 <= body["solvedValue"] <= 1.0


def test_solve_goal_infeasible_reports_best_achievable() -> None:
    # A stressed plan (high spend) with an unreachable target — the least spend in
    # bounds ($0) still can't hit 99.9% here; solver reports best-achievable, not raise.
    body = _solve(
        solveFor="annual_spend",
        annualSpend=400_000,
        accounts=[
            {
                "type": "traditional",
                "balance": 500_000,
                "allocation": {"us_equity": 0.9, "us_bonds": 0.1},
            }
        ],
        targetSuccess=0.999,
        bounds={"min": 350_000, "max": 800_000},
    )
    assert body["feasible"] is False
    assert "bestAchievable" in body
    assert body["bestAchievable"] == body["achievedSuccess"]
    assert body["bestAchievable"] < 0.999


def test_solve_goal_bad_solve_for_400() -> None:
    r = _client().post(
        "/api/planning/tools/solve_goal",
        json={**_SOLVE_BASE, "solveFor": "crystal_ball", "targetSuccess": 0.8},
    )
    assert r.status_code == 400
    assert "solveFor" in r.text


def test_solve_goal_bad_target_400() -> None:
    for bad in (0.0, 1.5, -0.2):
        r = _client().post(
            "/api/planning/tools/solve_goal",
            json={**_SOLVE_BASE, "solveFor": "annual_spend", "targetSuccess": bad},
        )
        assert r.status_code == 400
        assert "targetSuccess" in r.text


def test_solve_goal_bad_retirement_age_bounds_400() -> None:
    with pytest.raises(PlanningInputError, match="retirement_age bounds"):
        _solve_goal_tool(
            {
                **_SOLVE_BASE,
                "solveFor": "retirement_age",
                "targetSuccess": 0.80,
                "bounds": {"min": 40, "max": 70},  # 40 < currentAge 45
            },
            _FakeMarket(),
            _FakeRegimeEngine(),
        )


def test_solve_goal_deterministic() -> None:
    a = _solve(solveFor="annual_spend", targetSuccess=0.80)
    b = _solve(solveFor="annual_spend", targetSuccess=0.80)
    assert a == b  # pinned seed -> identical solve


def test_solve_goal_rejects_invalid_base_body_400() -> None:
    # The base body is still a full MC body — a bad allocation is rejected as usual.
    bad = {
        **_SOLVE_BASE,
        "solveFor": "annual_spend",
        "targetSuccess": 0.80,
        "accounts": [
            {
                "type": "traditional",
                "balance": 1000,
                "allocation": {"us_equity": 0.5, "us_bonds": 0.4},
            }
        ],
    }
    r = _client().post("/api/planning/tools/solve_goal", json=bad)
    assert r.status_code == 400
    assert "sums to" in r.text


# --- tax-table year fallback (audit 2026-11-30 item 9) ----------------------

_YEAR_AFTER_NEWEST_TAX_TABLE = max(_REFERENCE_TAX_TABLE_VERSION_BY_YEAR) + 1


def _tax_year_cases(year: int) -> list[tuple[str, dict[str, Any], tuple[str, ...]]]:
    """(tool, body for ``year``, path to the reported table year) per tax tool."""
    return [
        (
            "tax_bracket_headroom",
            {"taxableIncome": 100_000, "filingStatus": "single", "year": year},
            ("taxTableYear",),
        ),
        ("roth_conversion", {**_ROTH, "year": year}, ("taxTableYear",)),
        (
            "tax_aware_withdrawal",
            {
                "year": year,
                "filingStatus": "married_joint",
                "accounts": [
                    {"type": "taxable", "balance": 200_000, "allocation": {"x": 1.0}},
                    {"type": "traditional", "balance": 800_000, "allocation": {"x": 1.0}},
                ],
                "grossNeed": 120_000,
                "age": 65,
                "otherTaxableIncome": 0,
            },
            ("taxTableYear",),
        ),
        (
            "project_cash_flow",
            {
                "currentAge": 40,
                "retirementAge": 65,
                "terminalAge": 41,
                "currentIncome": 100_000,
                "currentExpenses": 40_000,
                "currentPortfolio": 0,
                "filingStatus": "married_joint",
                "taxYear": year,
            },
            ("assumptions", "taxTableYear"),
        ),
        (
            "income_layering",
            {
                "currentAge": 64,
                "terminalAge": 66,
                "retirementAge": 65,
                "earnedIncome": 120_000,
                "spendingTarget": 70_000,
                "filingStatus": "single",
                "accountBalances": {"taxable": 50_000, "traditional": 250_000, "roth": 25_000},
                "accountReturns": {"taxable": 0.03, "traditional": 0.03, "roth": 0.03},
                "taxYear": year,
            },
            ("assumptions", "taxTableYear"),
        ),
        (
            "inherited_ira_analysis",
            {
                "inheritedBalance": 300_000.0,
                "beneficiaryOrdinaryIncome": 90_000.0,
                "filingStatus": "single",
                "annualReturn": 0.04,
                "beneficiaryType": "other_designated_beneficiary",
                "taxYear": year,
            },
            ("taxTableYear",),
        ),
        (
            "sequence_conversions",
            {
                "contract": {
                    **_ROTH_CONTRACT,
                    "tax_year": year,
                    "intent": {"target_rule": "fill_to_irmaa_tier", "years": [year, year + 1]},
                }
            },
            ("bracketTableYear",),
        ),
    ]


@pytest.mark.parametrize(
    ("tool", "body", "path"),
    _tax_year_cases(_YEAR_AFTER_NEWEST_TAX_TABLE),
    ids=[case[0] for case in _tax_year_cases(_YEAR_AFTER_NEWEST_TAX_TABLE)],
)
def test_year_after_newest_tax_table_runs_and_reports_table_year_used(
    tool: str, body: dict[str, Any], path: tuple[str, ...]
) -> None:
    r = _client().post(f"/api/planning/tools/{tool}", json=body)
    assert r.status_code == 200, r.text
    reported: Any = r.json()
    for key in path:
        reported = reported[key]
    assert reported == max(_REFERENCE_TAX_TABLE_VERSION_BY_YEAR)


@pytest.mark.parametrize(
    ("tool", "body", "path"),
    _tax_year_cases(2027),
    ids=[case[0] for case in _tax_year_cases(2027)],
)
def test_2027_request_uses_the_2027_tax_table(
    tool: str, body: dict[str, Any], path: tuple[str, ...]
) -> None:
    r = _client().post(f"/api/planning/tools/{tool}", json=body)
    assert r.status_code == 200, r.text
    reported: Any = r.json()
    for key in path:
        reported = reported[key]
    assert reported == 2027


# CMS fact sheets "2026 / 2027 Medicare Parts A & B Premiums and Deductibles"
# (cms.gov/newsroom/fact-sheets/2026-medicare-parts-b-premiums-deductibles and
# .../2027-medicare-parts-b-premiums-deductibles, fetched 2026-11-30): per tier,
# (MAGI floor, Part B monthly adjustment, Part D monthly adjustment).
_CMS_IRMAA_TIERS: dict[tuple[int, str], list[tuple[float, float, float]]] = {
    (2026, "single"): [
        (109_000, 81.20, 14.50),
        (137_000, 202.90, 37.50),
        (171_000, 324.60, 60.40),
        (205_000, 446.30, 83.30),
        (500_000, 487.00, 91.00),
    ],
    (2026, "mfj"): [
        (218_000, 81.20, 14.50),
        (274_000, 202.90, 37.50),
        (342_000, 324.60, 60.40),
        (410_000, 446.30, 83.30),
        (750_000, 487.00, 91.00),
    ],
    (2026, "mfs"): [(109_000, 446.30, 83.30), (391_000, 487.00, 91.00)],
    (2027, "single"): [
        (112_000, 83.70, 15.40),
        (141_000, 209.40, 39.70),
        (177_000, 335.00, 64.00),
        (212_000, 460.60, 88.30),
        (500_000, 502.40, 96.40),
    ],
    (2027, "mfj"): [
        (224_000, 83.70, 15.40),
        (282_000, 209.40, 39.70),
        (354_000, 335.00, 64.00),
        (424_000, 460.60, 88.30),
        (750_000, 502.40, 96.40),
    ],
    (2027, "mfs"): [(112_000, 460.60, 88.30), (388_000, 502.40, 96.40)],
}


@pytest.mark.parametrize(
    ("premium_year", "filing_status"),
    list(_CMS_IRMAA_TIERS),
    ids=[f"{y}-{fs}" for y, fs in _CMS_IRMAA_TIERS],
)
def test_irmaa_for_a_premium_year_uses_that_years_cms_tiers(
    premium_year: int, filing_status: str
) -> None:
    tiers = _CMS_IRMAA_TIERS[(premium_year, filing_status)]
    for index, (floor, part_b, part_d) in enumerate(tiers, start=1):
        r = _client().post(
            "/api/planning/tools/irmaa_headroom",
            json={
                "filing_status": filing_status,
                "target_premium_year": premium_year,
                "magi_ex_conversion": floor + 1,
                "per_person": 1,
                "inflation": 0.03,
                "buffer": 0,
            },
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["tiers_source_year"] == premium_year
        assert body["current_tier_index"] == index
        assert body["projected_current_floor"] == floor
        assert body["current_annual_surcharge"] == pytest.approx((part_b + part_d) * 12)


# --- IRMAA tier year and table-year lines in the Roth/IRMAA analysis --------

_IRMAA_REGISTRIES = (
    planning_tables._REFERENCE_IRMAA_TIERS_BY_YEAR,
    planning_tables._REFERENCE_IRMAA_SOURCE_BY_YEAR,
    planning_tables._REFERENCE_IRMAA_LAST_VERIFIED_BY_YEAR,
)


def _register_irmaa_tiers(monkeypatch: pytest.MonkeyPatch, year: int) -> None:
    """Register, for this test only, the newest tiers again under ``year``."""
    newest = max(planning_tables._REFERENCE_IRMAA_TIERS_BY_YEAR)
    for registry in _IRMAA_REGISTRIES:
        monkeypatch.setitem(registry, year, registry[newest])


def _roth_contract_for(tax_year: int) -> dict[str, Any]:
    return {
        **_ROTH_CONTRACT,
        "tax_year": tax_year,
        "intent": {"target_rule": "fill_to_irmaa_tier", "years": [tax_year, tax_year + 1]},
    }


def test_roth_analysis_never_uses_irmaa_tiers_newer_than_its_premium_year(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    newest = max(planning_tables._REFERENCE_IRMAA_TIERS_BY_YEAR)
    tax_year = newest - 1  # first target premium year: newest + 1
    _register_irmaa_tiers(monkeypatch, newest + 2)  # tiers after the target premium year
    contract = _roth_contract_for(tax_year)

    r = _client().post("/api/planning/tools/analyze_roth_conversion", json={"contract": contract})
    assert r.status_code == 200, _response_text(r)
    body = r.json()
    assert body["snapshot"]["irmaa_tiers_source_year"] == newest
    assert body["years"][0]["irmaa"]["tiers_source_year"] == newest

    r = _client().post("/api/planning/tools/sequence_conversions", json={"contract": contract})
    assert r.status_code == 200, r.text
    assert r.json()["irmaaTiersSourceYear"] == newest


def test_roth_analysis_for_a_later_year_names_the_table_years_used() -> None:
    newest_tax = max(_REFERENCE_TAX_TABLE_VERSION_BY_YEAR)
    newest_irmaa = max(planning_tables._REFERENCE_IRMAA_TIERS_BY_YEAR)
    r = _client().post(
        "/api/planning/tools/analyze_roth_conversion", json={"contract": _roth_contract_for(2035)}
    )
    assert r.status_code == 200, _response_text(r)
    body = r.json()
    assert body["snapshot"]["bracket_table_year"] == newest_tax
    assert body["snapshot"]["irmaa_tiers_source_year"] == newest_irmaa
    assert body["years"][0]["recommended_amount"] > 0
    assert (
        f"Tax year 2035 uses the {newest_tax} federal tax tables, "
        "the newest registered for that year or earlier."
    ) in body["assumptions"]
    assert (
        f"IRMAA premium year 2037 uses the {newest_irmaa} IRMAA tiers, "
        "the newest registered for that year or earlier."
    ) in body["assumptions"]


def test_roth_analysis_on_registered_years_has_no_table_year_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tax_year = _ROTH_CONTRACT["tax_year"]
    assert tax_year in _REFERENCE_TAX_TABLE_VERSION_BY_YEAR
    _register_irmaa_tiers(monkeypatch, tax_year + 2)  # the first target premium year
    r = _client().post(
        "/api/planning/tools/analyze_roth_conversion",
        json={"contract": _roth_contract_for(tax_year)},
    )
    assert r.status_code == 200, _response_text(r)
    body = r.json()
    assert body["snapshot"]["irmaa_tiers_source_year"] == tax_year + 2
    assert not [
        line
        for line in body["assumptions"]
        if line.startswith(("Tax year ", "IRMAA premium year "))
    ]


def test_two_worker_snapshot_and_survivors() -> None:
    path = "/api/planning/tools/household_social_security_benefits"
    request = {
        "contractVersion": CONTRACT_VERSION,
        "primaryPiaMonthly": 3000,
        "spousePiaMonthly": 800,
        "primaryClaimAge": 67,
        "spouseClaimAge": 67,
        "primaryFraAge": 67,
        "spouseFraAge": 67,
    }
    client = _client()
    response = client.post(path, json=request)
    assert response.status_code == 200
    body = response.json()
    assert body["contractVersion"] == CONTRACT_VERSION
    assert body["spouse"]["payableMonthlyBenefit"] == 1500
    assert body["householdMonthlyBenefit"] == 4500
    assert body["survivorIfPrimaryDiesMonthlyBenefit"] == 3000
    assert body["survivorIfSpouseDiesMonthlyBenefit"] == 3000
    single_earner = {**request, "spousePiaMonthly": 0}
    assert client.post(path, json=single_earner).json()["spouse"]["spousalMonthlyBenefit"] == 1500
    assert client.post(path, json={**single_earner, "primaryPiaMonthly": 0}).status_code == 400
    for invalid in (
        {"primaryClaimAge": 61},
        {"spouseFraAge": 66.5},
        {"spousePiaMonthly": False},
        {"spousalRate": 1},
        {"claimOffset": 2},
    ):
        error = client.post(path, json={**request, **invalid})
        assert error.status_code == 400
        field = next(iter(invalid))
        assert (field if field in request else "Unexpected field") in error.text


def _household_request() -> dict[str, Any]:
    body = _MC_PAYLOAD.copy()
    for key in ("currentAge", "retirementAge", "horizonAge", "guaranteedIncome", "filingStatus"):
        del body[key]
    body["household"] = {
        "version": "household.v1",
        "asOfYear": 2030,
        "spendingStartYear": 2050,
        "people": [
            {
                "currentAge": 45,
                "terminalAge": 95,
                "benefit": {
                    "kind": "benefit",
                    "annualAmount": 42000,
                    "startYear": 2052,
                    "colaRate": 0.02,
                },
            }
        ],
    }
    return body


def test_household_one_person_matches_single_person() -> None:
    client = _client()
    url = "/api/planning/tools/monte_carlo_decumulation"
    original = client.post(url, json=_MC_PAYLOAD)
    household = client.post(url, json=_household_request())
    assert original.status_code == household.status_code == 200
    assert original.json() == household.json()


def test_household_shares_one_portfolio_and_stops_each_benefit_at_its_horizon() -> None:
    client = _client()
    url = "/api/planning/tools/monte_carlo_decumulation"
    body = _household_request()
    body["spendColaRate"] = 0
    scope = body["household"]
    scope["spendingStartYear"] = 2031
    scope["people"] = [
        {
            "currentAge": 80,
            "terminalAge": 83,
            "benefit": {"kind": "benefit", "annualAmount": 10000, "startYear": 2028},
        },
        {
            "currentAge": 72,
            "terminalAge": 77,
            "benefit": {"kind": "benefit", "annualAmount": 20000, "startYear": 2032},
        },
    ]
    # No draw or deposit in 2030. Then one benefit, both, then only the second.
    reference = {
        **_MC_PAYLOAD,
        "currentAge": 72,
        "horizonAge": 77,
        "retirementAge": 73,
        "guaranteedIncome": [],
        "spendSchedule": [
            {"mode": "override", "startAge": age, "amount": amount}
            for age, amount in enumerate((110000, 90000, 100000, 100000), start=73)
        ],
    }
    result = client.post(url, json=body)
    assert result.status_code == 200
    output = result.json()
    assert (
        output["medianBalanceByYear"]
        == client.post(url, json=reference).json()["medianBalanceByYear"]
    )
    assert "depletionAgePercentiles" not in output["depletionStats"]
    assert all("age" not in row for row in output["depletionCurve"])
    scope["people"].reverse()
    assert client.post(url, json=body).json() == output
    scope["people"][0]["benefit"] = {"kind": "none"}
    assert client.post(url, json=body).status_code == 200
    del scope["people"][0]["benefit"]
    assert client.post(url, json=body).status_code == 400


def test_household_one_person_contribution_matches_single_person() -> None:
    client = _client()
    url = "/api/planning/tools/monte_carlo_decumulation"
    body = _household_request()
    body["household"]["annualContribution"] = 25000
    # Same seed, same saving through the single-person field: retirementAge 65
    # is spending start 2050 for a person aged 45 in 2030.
    original = client.post(url, json={**_MC_PAYLOAD, "annualContribution": 25000})
    household = client.post(url, json=body)
    assert original.status_code == household.status_code == 200
    single = original.json()
    output = household.json()
    assert single.pop("annualContribution") == {
        "annualAmount": 25000,
        "firstAge": 45,
        "lastAge": 64,
    }
    assert output.pop("householdContribution") == {
        "annualAmount": 25000,
        "firstYear": 2030,
        "lastYear": 2049,
    }
    assert single == output


def test_household_contribution_adds_each_year_before_spending_starts() -> None:
    client = _client()
    url = "/api/planning/tools/monte_carlo_decumulation"
    body = _household_request()
    # Pinned returns: zero mean and zero volatility, so every path is identical.
    body["returnModel"] = "multivariate_normal"
    body["assetClasses"] = [
        {**asset, "expectedReturn": 0, "volatility": 0} for asset in body["assetClasses"]
    ]
    scope = body["household"]
    scope["spendingStartYear"] = 2034
    scope["people"] = [
        {"currentAge": 60, "terminalAge": 90, "benefit": {"kind": "none"}},
        {
            "currentAge": 58,
            "terminalAge": 95,
            "benefit": {"kind": "benefit", "annualAmount": 24000, "startYear": 2036},
        },
    ]
    without = client.post(url, json=body).json()
    scope["annualContribution"] = 0
    assert client.post(url, json=body).json() == without
    scope["annualContribution"] = 10000
    output = client.post(url, json=body).json()
    assert output["householdContribution"]["lastYear"] == 2033
    rise = [
        round(a - b, 2)
        for a, b in zip(
            output["medianBalanceByYear"][:4], without["medianBalanceByYear"][:4], strict=True
        )
    ]
    assert rise == [10000, 20000, 30000, 40000]
    assert without["medianBalanceByYear"][:4] == [1500000] * 4
    scope["annualContribution"] = -1
    assert client.post(url, json=body).status_code == 400
    scope["annualContribution"] = 10000
    scope["spendingStartYear"] = 2030
    assert client.post(url, json=body).status_code == 400


def test_single_person_contribution_adds_each_year_before_retirement() -> None:
    client = _client()
    url = "/api/planning/tools/monte_carlo_decumulation"
    # Pinned returns: zero mean and zero volatility, so every path is identical.
    body = {
        **_MC_PAYLOAD,
        "returnModel": "multivariate_normal",
        "assetClasses": [
            {**asset, "expectedReturn": 0, "volatility": 0} for asset in _MC_PAYLOAD["assetClasses"]
        ],
    }
    without = client.post(url, json=body).json()
    assert "annualContribution" not in without
    assert client.post(url, json={**body, "annualContribution": 0}).json() == without
    output = client.post(url, json={**body, "annualContribution": 10000}).json()
    assert output["annualContribution"] == {"annualAmount": 10000, "firstAge": 45, "lastAge": 64}
    rise = [
        round(a - b, 2)
        for a, b in zip(output["medianBalanceByYear"], without["medianBalanceByYear"], strict=True)
    ]
    # Ages 45 through 64 each add 10,000; from retirement at 65 the saving stops.
    assert rise[:20] == [10000 * (year + 1) for year in range(20)]
    assert rise[20] == 200000
    assert without["medianBalanceByYear"][:20] == [1500000] * 20
    for bad in (-1, "10000", True, None):
        assert client.post(url, json={**body, "annualContribution": bad}).status_code == 400
    retired = {**body, "retirementAge": 45, "annualContribution": 10000}
    assert client.post(url, json=retired).status_code == 400


@pytest.mark.parametrize(
    ("years", "expected"),
    [
        ({"baseYear": 2027}, 2027),
        ({"baseYear": 2027, "taxYear": 2026}, 2026),
        ({"baseYear": 2025}, 2026),
        ({}, 2026),
    ],
)
@pytest.mark.parametrize(
    ("tool", "inputs"),
    [
        (
            "project_cash_flow",
            {
                "retirementAge": 65,
                "currentIncome": 100_000,
                "currentExpenses": 40_000,
                "currentPortfolio": 0,
            },
        ),
        (
            "income_layering",
            {"spendingTarget": 70_000, "accountBalances": {"traditional": 250_000}},
        ),
    ],
)
def test_projection_tax_year_follows_base_year(
    tool: str, inputs: dict[str, Any], years: dict[str, int], expected: int
) -> None:
    body = {"currentAge": 64, "terminalAge": 66, "filingStatus": "single", **inputs, **years}
    response = _call_gateway_tool(tool, body)
    assert response.status_code == 200
    assert _response_json(response)["assumptions"]["taxTableYear"] == expected
