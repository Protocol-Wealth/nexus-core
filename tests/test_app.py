# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Tests for the nexus-core FastAPI application.

Hermetic — fake data providers are injected. The regime tests reuse the shared ``conftest.py``
stub providers, exercising the real classification pipeline against fixed data.
"""

from __future__ import annotations

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

import nexus_core.app.main as app_main
from nexus_core.app import create_app
from nexus_core.data.providers import PriceBar, Quote
from nexus_core.engine.accounting import PriceHistorian


class _FakeMarket:
    """Market data provider returning canned values for app tests."""

    def get_quote(self, symbol: str) -> Quote | None:
        if symbol == "UNKNOWN":
            return None
        return Quote(symbol=symbol, price=123.45, timestamp="2026-01-05T00:00:00Z")

    def get_price_history(
        self, symbol: str, *, days: int = 365, interval: str = "1d"
    ) -> list[PriceBar]:
        if symbol == "UNKNOWN":
            return []
        return [
            PriceBar(timestamp="2026-01-02", open=1.0, high=2.0, low=0.5, close=1.5, volume=10.0),
            PriceBar(timestamp="2026-01-03", open=1.5, high=2.5, low=1.0, close=2.0, volume=20.0),
        ]


class _FakeMacro:
    """Macro data provider returning canned values for app tests."""

    def __init__(self, *, configured: bool = True) -> None:
        self._configured = configured

    def get_series(self, series_id: str) -> float | None:
        return 4.31 if series_id == "DGS10" else None

    def get_series_observation(self, series_id: str) -> tuple[float, str] | None:
        value = self.get_series(series_id)
        return (value, "2026-01-05") if value is not None else None

    def is_configured(self) -> bool:
        return self._configured


def _rest_client(macro: _FakeMacro | None = None) -> TestClient:
    app = create_app(
        market=_FakeMarket(),
        macro=macro if macro is not None else _FakeMacro(),
    )
    return TestClient(app)


def test_health() -> None:
    with _rest_client() as client:
        response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "nexus-core"


def test_regime_endpoint(stub_market: object, stub_fred: object) -> None:
    app = create_app(market=stub_market, macro=stub_fred)  # type: ignore[arg-type]
    with TestClient(app) as client:
        response = client.get("/api/regime")
    assert response.status_code == 200
    body = response.json()
    assert "regime" in body
    assert "confidence_score" in body
    assert isinstance(body["signal_statuses"], list)


def test_regime_signals_endpoint(stub_market: object, stub_fred: object) -> None:
    app = create_app(market=stub_market, macro=stub_fred)  # type: ignore[arg-type]
    with TestClient(app) as client:
        response = client.get("/api/regime/signals")
    assert response.status_code == 200
    assert "vix" in response.json()


def test_regime_history_503_when_db_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    # DATABASE_URL is set but Cloud SQL is momentarily unreachable: the read
    # raises DatabaseUnavailableError → the route degrades to 503, never 500.
    from nexus_core.data.db import DatabaseUnavailableError

    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg:///x?host=/cloudsql/y")

    async def fake_read(limit: int = 365) -> list[dict[str, object]]:
        raise DatabaseUnavailableError("regime history is temporarily unavailable")

    monkeypatch.setattr("nexus_core.app.routes.read_regime_history", fake_read)
    app = create_app(market=_FakeMarket(), macro=_FakeMacro())
    with TestClient(app) as client:
        assert client.get("/api/regime/history").status_code == 503


def test_rest_receives_injected_price_historian(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, PriceHistorian] = {}

    def fake_accounting_router(*, price_historian: PriceHistorian) -> APIRouter:
        seen["rest"] = price_historian
        return APIRouter()

    monkeypatch.setattr(app_main, "build_accounting_router", fake_accounting_router)
    historian = PriceHistorian([])

    app_main.create_app(
        market=_FakeMarket(),
        macro=_FakeMacro(),
        price_historian=historian,
    )

    assert seen == {"rest": historian}


def test_cache_control_headers() -> None:
    """Public GET endpoints advertise an edge-cacheable TTL; /health is no-store."""
    with _rest_client() as client:
        assert client.get("/api/regime").headers.get("cache-control") == "public, max-age=900"
        assert (
            client.get("/api/regime/signals").headers.get("cache-control") == "public, max-age=900"
        )
        assert client.get("/health").headers.get("cache-control") == "no-store"


def test_security_headers_on_json_and_errors() -> None:
    with _rest_client() as client:
        for response in (client.get("/health"), client.get("/")):
            assert response.headers.get("x-content-type-options") == "nosniff"
            assert response.headers.get("x-frame-options") == "DENY"
            assert "referrer-policy" in response.headers
            assert "content-security-policy" not in response.headers
