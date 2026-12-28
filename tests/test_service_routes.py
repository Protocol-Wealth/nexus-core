# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""The deployed REST surface, including the service-key and audit boundaries."""

import pytest
from fastapi.testclient import TestClient

from nexus_core.app import create_app

_KEY = "synthetic-service-key-for-route-tests"
_HEADERS = {
    "Authorization": f"Bearer {_KEY}",
    "X-PW-Audit-Id": "11111111-2222-3333-4444-555555555555",
}
_PLANNING = {
    "monte_carlo_decumulation",
    "glide_path",
    "tax_aware_withdrawal",
    "correlation_matrix",
    "regime_return_generator",
    "capital_market_assumptions",
    "roth_conversion",
    "analyze_roth_conversion",
    "sequence_conversions",
    "irmaa_headroom",
    "sequence_of_returns_stress",
    "rmd",
    "tax_bracket_headroom",
    "social_security_claiming",
    "household_social_security_benefits",
    "regime_conditioned_swr",
    "portfolio_xray",
    "fire",
    "risk_metrics",
    "rebalance",
    "optimize_allocation",
    "build_planning_report",
    "analyze_goals",
    "solve_goal",
    "project_cash_flow",
    "cashflow_planning_bridge",
    "household_alm_snapshot",
    "cash_reserve_analysis",
    "budget_pacing_projection",
    "income_layering",
    "inherited_ira_analysis",
    "risk_based_guardrails",
}
_ACCOUNTING = {
    "describe",
    "price_history",
    "decode_onchain_events",
    "compute_cost_basis",
    "onchain_pnl_report",
}


@pytest.fixture
def client(monkeypatch, stub_market, stub_fred):
    monkeypatch.setenv("NEXUS_ACCESS_MODE", "restricted")
    monkeypatch.setenv("NEXUS_API_KEYS", _KEY)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr("nexus_core.app.scoring.build_fundamentals", lambda ticker: {})
    with TestClient(create_app(market=stub_market, macro=stub_fred)) as client:
        yield client


def test_service_routes(client):
    assert client.get("/health").status_code == 200
    assert client.get("/health/db").status_code == 401
    assert client.get("/health/db", headers=_HEADERS).json() == {"database": "unconfigured"}
    for path in (
        "/api/regime",
        "/api/regime/signals",
        "/api/score/TEST",
        "/api/regime/history",
        "/api/benchmarks/history",
    ):
        assert client.get(path).status_code == 401
        response = client.get(path, headers=_HEADERS)
        assert response.status_code == (503 if path.endswith("/history") else 200)
        assert response.headers["x-nexus-authenticated"] == "restricted"


@pytest.mark.parametrize(("group", "tools"), [("planning", _PLANNING), ("accounting", _ACCOUNTING)])
def test_tool_routes(client, group, tools):
    path = f"/api/{group}/tools"
    assert client.get(path).status_code == 401
    discovery = client.get(path, headers=_HEADERS)
    assert discovery.status_code == 200
    assert tools <= set(discovery.json()["tools"])
    for tool in tools:
        url = f"{path}/{tool}"
        assert client.post(url).status_code == 401
        # Empty input reaches the gateway's JSON validation without running a provider.
        assert client.post(url, headers=_HEADERS).status_code == 400


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/"),
        ("GET", "/mcp-guide"),
        ("GET", "/llms.txt"),
        ("GET", "/llms-full.txt"),
        ("GET", "/docs"),
        ("GET", "/docs/oauth2-redirect"),
        ("GET", "/redoc"),
        ("GET", "/openapi.json"),
        ("GET", "/.well-known/security.txt"),
        ("GET", "/.well-known/ai-disclosure.json"),
        ("GET", "/robots.txt"),
        ("GET", "/sitemap.xml"),
        ("GET", "/.well-known/api-catalog"),
        ("GET", "/.well-known/mcp/server-card.json"),
        ("GET", "/.well-known/oauth-protected-resource"),
        ("GET", "/.well-known/oauth-protected-resource/mcp"),
        ("GET", "/.well-known/oauth-authorization-server"),
        ("GET", "/authorize"),
        ("GET", "/mcp"),
        ("GET", "/mcp/"),
        ("GET", "/mcp/tools"),
        ("POST", "/register"),
        ("POST", "/token"),
        ("POST", "/mcp"),
        ("POST", "/mcp/"),
        ("POST", "/mcp/tools/glide_path"),
        ("GET", "/api/market/quote/{symbol}"),
        ("GET", "/api/market/history/{symbol}"),
        ("GET", "/api/economic/{series_id}"),
        ("GET", "/api/usage"),
        ("GET", "/api/benchmarks"),
        ("GET", "/api/benchmarks/series"),
        ("GET", "/api/chain/chains"),
        ("GET", "/api/chain/balance/{chain}/{address}"),
        ("GET", "/api/chain/native/{address}"),
        ("GET", "/api/layers"),
        ("GET", "/api/layer/{ticker}"),
        ("GET", "/api/lp/chains"),
        ("GET", "/api/lp/uniswap-v3/{chain}/positions"),
        ("GET", "/api/lp/uniswap-v3/{chain}/{token_id}/analytics"),
        ("GET", "/api/lp/uniswap-v3/{chain}/{token_id}/vs-benchmark"),
        ("GET", "/api/lp/aerodrome/{token_id}/analytics"),
        ("GET", "/api/options/price"),
        ("GET", "/api/options/overlay/covered-call"),
        ("GET", "/api/options/overlay/cash-secured-put"),
        ("GET", "/api/options/overlay/collar"),
        ("POST", "/api/options/overlay/collar-screen"),
        ("POST", "/api/options/overlay/collar-book"),
        ("GET", "/api/options/equity/{symbol}/expirations"),
        ("GET", "/api/options/equity/{symbol}/chain"),
        ("GET", "/api/options/crypto/currencies"),
        ("GET", "/api/options/crypto/{currency}/instruments"),
        ("GET", "/api/options/crypto/instrument/{instrument_name}"),
        ("GET", "/api/options/crypto/{currency}/covered-call"),
        ("GET", "/api/options/crypto/{currency}/covered-call-chain"),
        ("GET", "/api/options/crypto/{currency}/iv-term-structure"),
        ("GET", "/api/options/crypto/{currency}/vol-skew"),
        ("GET", "/api/options/crypto/{currency}/regime-overwrite"),
        ("GET", "/api/options/crypto/{currency}/protective-put"),
        ("GET", "/api/options/crypto/{currency}/collar"),
        ("POST", "/api/options/crypto/{currency}/ladder"),
        ("POST", "/api/options/crypto/{currency}/roll"),
        ("POST", "/api/options/crypto/{currency}/book/mtm"),
        ("POST", "/api/options/crypto/{currency}/book/scenario"),
        ("GET", "/api/solana/price/{mint}"),
        ("GET", "/api/solana/prices"),
        ("GET", "/api/vaults/chains"),
        ("GET", "/api/vaults"),
        ("GET", "/api/wallet/{address}"),
    ],
)
def test_removed_routes(client, method, path):
    # Check the route template first so a provider miss cannot count as removal.
    assert method.lower() not in client.app.openapi()["paths"].get(path, {})
    # A missing key would mask a missing /api route with the gate's 401.
    headers = _HEADERS if path.startswith("/api/") else {}
    assert client.request(method, path, headers=headers, follow_redirects=False).status_code == 404
