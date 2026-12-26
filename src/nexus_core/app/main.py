# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""FastAPI application factory for the read-only calculation service."""

from __future__ import annotations

import logging

from fastapi import FastAPI

from .. import __version__
from ..data import db
from ..data.macro import FredMacroData
from ..data.market import (
    CachedMarketData,
    CoinGeckoMarketData,
    CompositeMarketData,
    MarketStackMarketData,
    MboumMarketData,
    UsageTrackingMarketData,
    YFinanceMarketData,
)
from ..data.providers import MacroDataProvider, MarketDataProvider
from ..engine.accounting import PriceHistorian, build_default_historian
from ..engine.regime import RegimeEngine
from .access_gate import NexusAccessGate, validate_access_keys
from .accounting import build_accounting_router
from .planning import build_planning_router
from .routes import build_router
from .scoring import build_score_router
from .security_headers import SecurityHeadersMiddleware
from .snapshots import build_snapshots_router

logger = logging.getLogger(__name__)


def build_market_provider() -> CachedMarketData:
    """Assemble the cached, composite market data provider.

    yfinance is the keyless default; MBOUM and MarketStack (keyed, quota-limited)
    and CoinGecko follow in turn. The MBOUM / MarketStack adapters are wrapped in
    usage trackers so the deployment can monitor their quota consumption, and the
    whole composite is wrapped in a TTL cache so repeated requests don't re-hit
    upstream (a keyed provider with no configured key short-circuits to a miss
    without issuing a request).
    """
    providers: list[MarketDataProvider] = []
    try:
        providers.append(YFinanceMarketData())
    except ImportError:
        logger.warning("yfinance not installed; the keyless market provider is unavailable")
    mboum = UsageTrackingMarketData(MboumMarketData(), "mboum")
    marketstack = UsageTrackingMarketData(MarketStackMarketData(), "marketstack")
    providers.append(mboum)
    providers.append(marketstack)
    providers.append(CoinGeckoMarketData())
    return CachedMarketData(CompositeMarketData(providers), tracked=[mboum, marketstack])


def create_app(
    *,
    market: MarketDataProvider | None = None,
    macro: MacroDataProvider | None = None,
    engine: RegimeEngine | None = None,
    price_historian: PriceHistorian | None = None,
) -> FastAPI:
    """Build and return the nexus-core FastAPI application.

    Args:
        market: Market data provider. Defaults to the composite of all
            configured sources. Inject a fake for hermetic tests.
        macro: Macro data provider. Defaults to a FRED provider.
        engine: Regime engine. Defaults to one wired from ``market`` + ``macro``.
        price_historian: Onchain accounting price resolver.
    """
    validate_access_keys()
    if market is None:
        market = build_market_provider()
    if macro is None:
        macro = FredMacroData()
    if engine is None:
        engine = RegimeEngine(market_data=market, macro_data=macro)
    if price_historian is None:
        price_historian = build_default_historian()

    app = FastAPI(title="Nexus Core", version=__version__, openapi_url=None)
    app.add_middleware(NexusAccessGate)
    app.add_middleware(SecurityHeadersMiddleware)

    app.include_router(build_router(engine=engine))
    app.include_router(build_score_router(market=market, regime_engine=engine))
    app.include_router(build_snapshots_router())
    app.include_router(build_planning_router(market=market, regime_engine=engine))
    app.include_router(build_accounting_router(price_historian=price_historian))

    @app.get("/health/db", include_in_schema=False)
    async def health_db() -> dict[str, str]:
        """DB connectivity probe for the private market-data instance."""
        if not db.is_configured():
            return {"database": "unconfigured"}
        return {"database": "ok" if await db.ping() else "unreachable"}

    return app


__all__ = ["build_market_provider", "create_app"]
