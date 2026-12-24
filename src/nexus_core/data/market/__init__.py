# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""Market data integrations.

Concrete :class:`~nexus_core.data.providers.MarketDataProvider` implementations:

- :class:`YFinanceMarketData` — Yahoo Finance via ``yfinance``. Keyless.
- :class:`MboumMarketData` — MBOUM API. Yahoo-style symbols. Key required.
- :class:`MarketStackMarketData` — MarketStack v2 EOD. Key required.
- :class:`CoinGeckoMarketData` — CoinGecko crypto data. Key optional.
- :class:`CompositeMarketData` — ordered fallback across the above.
- :class:`CachedMarketData` — TTL cache over a provider (cuts upstream quota use).
- :class:`UsageTrackingMarketData` — per-provider call counter for monitoring.

Third-party libraries (install with ``pip install pw-nexus-core[market]``):

- yfinance (Apache 2.0) - https://github.com/ranaroussi/yfinance

The MBOUM / MarketStack / CoinGecko adapters are pure REST clients and need
only the core ``httpx`` dependency.

Prior art we learned from (not a dependency; no code copied):

- OpenBB - data aggregation patterns
"""

from .cache import CachedMarketData, UsageTrackingMarketData
from .coingecko_provider import CoinGeckoMarketData
from .composite import CompositeMarketData
from .marketstack_provider import MarketStackMarketData
from .mboum_provider import MboumMarketData
from .yfinance_provider import YFinanceMarketData

__all__ = [
    "CachedMarketData",
    "CoinGeckoMarketData",
    "CompositeMarketData",
    "MarketStackMarketData",
    "MboumMarketData",
    "UsageTrackingMarketData",
    "YFinanceMarketData",
]
