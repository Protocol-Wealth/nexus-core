# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""FastMCP server scaffold for nexus-core.

Wraps the regime and scoring engines as MCP tools so Claude, Cursor, and any
other MCP-compatible client can call them directly.

The minimum to stand up a server:

    from nexus_core.mcp.server import build_server
    from nexus_core.engine.regime import RegimeEngine

    engine = RegimeEngine(market_data=my_market, macro_data=my_macro)
    server = build_server(regime_engine=engine)
    server.run()

This is a reference scaffold — production deployments typically add
authentication (OAuth resource server), rate limiting, audit logging, and
response filtering. The ``filters`` parameter lets you wire those in without
modifying this module.

Requires ``fastmcp>=2.0.0``. Install via::

    pip install pw-nexus-core[mcp]
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import datetime
from typing import Any, Protocol, cast

try:
    from fastmcp import FastMCP
    from mcp.types import ToolAnnotations
except ImportError:  # pragma: no cover
    FastMCP = None  # type: ignore[assignment,misc]
    ToolAnnotations = None  # type: ignore[assignment,misc]

from ... import __version__
from ...app.planning.contract import CONTRACT_VERSION as PLANNING_CONTRACT_VERSION
from ...data.derivatives import DeribitClient, MboumOptionsClient
from ...data.onchain import DefiLlamaClient
from ...data.providers import MacroDataProvider, MarketDataProvider
from ...disclaimers import TERSE
from ...engine.planning.regime import to_generic_regime
from ...engine.pricing import (
    BookPosition,
    ChainQuote,
    CollarBookPosition,
    CollarScreenPosition,
    LadderLeg,
    OptionKind,
    assemble_collar_book,
    book_mtm,
    bs_price,
    cash_secured_put_overlay,
    collar_overlay,
    covered_call_ladder,
    covered_call_overlay,
    greeks,
    iv_term_structure,
    rank_covered_calls,
    regime_conditioned_overwrite,
    roll_analysis,
    scenario_stress,
    screen_collars,
    vol_skew,
)
from ...engine.pricing.crypto_overlays import Settlement
from ...engine.pricing.crypto_overlays import crypto_collar as _crypto_collar
from ...engine.pricing.crypto_overlays import crypto_covered_call as _crypto_covered_call
from ...engine.pricing.crypto_overlays import crypto_protective_put as _crypto_protective_put
from ...engine.regime import RegimeEngine, RegimeResult
from ...engine.scoring import ScoringFramework, format_structured
from ...engine.scoring.emf.layers import describe_layer

logger = logging.getLogger(__name__)

#: Upper bound on option tenor (days), mirroring the REST surface's le=1095.
_MAX_OPTION_DAYS = 1095

#: Batch cap for the equity collar screen, mirroring the REST route.
_COLLAR_SCREEN_MAX_POSITIONS = 25

#: Bounds for the collar-book worksheet, mirroring the REST route.
_COLLAR_BOOK_MAX_POSITIONS = 50
_COLLAR_BOOK_NOTIONAL_MIN = 10_000.0
_COLLAR_BOOK_NOTIONAL_MAX = 1e9
_COLLAR_BOOK_N_MIN = 1
_COLLAR_BOOK_N_MAX = 50
_COLLAR_BOOK_WEIGHT_MIN = 1.0
_COLLAR_BOOK_WEIGHT_MAX = 100.0

#: Ticker shape for the equity option chain tools, mirroring the REST routes.
_EQUITY_SYMBOL_RE = re.compile(r"^[A-Za-z0-9.\-]{1,10}$")

# Tool annotations (MCP spec hints). Every nexus-core tool is read-only — these
# let clients (claude.ai, Cursor) show a read-only badge and auto-approve calls
# instead of prompting per invocation. ``openWorldHint`` = touches a live
# upstream; the pure-compute tools set it False.
_RO_OPEN = (
    ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=True)
    if ToolAnnotations is not None
    else None
)
_RO_CLOSED = (
    ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
    if ToolAnnotations is not None
    else None
)


class ResponseFilter(Protocol):
    """Post-process a tool response before it leaves the server.

    Typical uses: PII redaction, tier-based response scrubbing, audit logging.
    Filters are composable — register multiple and they run in sequence.
    """

    def __call__(
        self,
        tool_name: str,
        response: dict[str, Any],
        *,
        auth_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...


def build_server(
    *,
    name: str = "nexus-core",
    regime_engine: RegimeEngine | None = None,
    scoring_framework: ScoringFramework | None = None,
    score_context_factory: Callable[[str], Any] | None = None,
    market: MarketDataProvider | None = None,
    macro: MacroDataProvider | None = None,
    deribit: DeribitClient | None = None,
    mboum_options: MboumOptionsClient | None = None,
    defillama: DefiLlamaClient | None = None,
    filters: list[ResponseFilter] | None = None,
    disclaimer: str | None = None,
    extra_tools: Sequence[tuple[str, str, Callable[..., str]]] | None = None,
    extra_tool_categories: dict[str, Sequence[str]] | None = None,
    contract_versions: dict[str, str] | None = None,
    tool_profile: str = "full",
) -> Any:
    """Build a FastMCP server with regime + scoring tools.

    Args:
        name: MCP server name.
        regime_engine: Pre-configured ``RegimeEngine``. If None, regime tools
            are not registered.
        scoring_framework: Pre-configured ``ScoringFramework``. If None,
            scoring tools are not registered.
        score_context_factory: Callable mapping a ticker to a scoring context.
            Required if ``scoring_framework`` is passed.
        mboum_options: MBOUM equity option chain client. If None, the equity
            option chain tools are not registered; if supplied but unkeyed the
            tools register and report the missing key per call (degrade, never
            fake data).
        filters: Response post-processors applied before return.
        disclaimer: Appended to every financial-content tool response. Keep
            this aligned with your regulator's disclosure requirements.
        extra_tools: Additional tools to register, as ``(name, description,
            fn)`` triples where ``fn`` is a JSON-string-returning callable.
            Kept generic so the library scaffold stays decoupled from any
            specific tool layer — the deployment wires its own tools (e.g. the
            planning and accounting gateways) in through here.
        extra_tool_categories: Optional native ``describe`` category-to-tool
            mapping for ``extra_tools``. Unlisted tools appear under ``other``;
            names that are not registered fail construction.
        contract_versions: Optional additional contract versions exposed by the
            top-level ``describe`` response.
        tool_profile: ``"full"`` registers the complete tool set. ``"demo"``
            registers only closed-world demo tools that do not call live vendor
            providers when running a local server.

    Returns:
        A configured ``FastMCP`` instance. Call ``.run()`` to start.
    """
    if FastMCP is None:
        raise ImportError("fastmcp is required. Install with: pip install pw-nexus-core[mcp]")

    # mask_error_details=True: if any tool body ever raises an unexpected
    # exception, FastMCP returns a generic ToolError instead of leaking str(e)
    # (which could carry an upstream URL, key, or internal path) to the client.
    mcp = FastMCP(name, mask_error_details=True)
    filters = filters or []
    demo_profile = tool_profile.strip().lower() == "demo"
    # Never hand-write a disclaimer: default to the canonical TERSE so any
    # caller that omits one still emits the single-source regulatory copy.
    disclaimer = disclaimer or TERSE
    extra_tools = tuple(extra_tools or ())
    ordered_extra_names = [name for name, _description, _fn in extra_tools]
    registered_extra_names = {name for name, _description, _fn in extra_tools}
    if extra_tool_categories is None:
        described_extra_categories = {"planning": ordered_extra_names}
    else:
        described_extra_categories = {
            category: list(names) for category, names in extra_tool_categories.items()
        }
        described_names = {name for names in described_extra_categories.values() for name in names}
        unknown_descriptions = described_names - registered_extra_names
        if unknown_descriptions:
            unknown = ", ".join(sorted(unknown_descriptions))
            raise ValueError(f"extra tool categories reference unregistered tools: {unknown}")
        uncategorized = registered_extra_names - described_names
        if uncategorized:
            described_extra_categories["other"] = sorted(uncategorized)

    # --------------------------- Regime tools ---------------------------

    if regime_engine is not None:

        @mcp.tool(annotations=_RO_OPEN)
        def current_regime() -> str:
            """Get the current macro regime classification.

            Returns the regime code, confidence, days in regime, and the
            rationale supporting the classification.
            """
            result = regime_engine.classify()
            response = _serialize_regime(result, disclaimer)
            response = _apply_filters("current_regime", response, filters, {})
            return json.dumps(response, indent=2)

        @mcp.tool(annotations=_RO_OPEN)
        def regime_signals() -> str:
            """Get the raw signal readings used for regime classification."""
            signals = regime_engine.fetch_signals()
            response = {"signals": signals.to_dict(), "disclaimer": disclaimer}
            response = _apply_filters("regime_signals", response, filters, {})
            return json.dumps(response, indent=2)

    # --------------------------- Scoring tools ---------------------------

    if scoring_framework is not None and score_context_factory is not None:

        @mcp.tool(annotations=_RO_OPEN)
        def score_asset(ticker: str) -> str:
            """Score an asset using the configured N-check framework.

            Args:
                ticker: Asset identifier (e.g. "AAPL", "BTC-USD").

            Returns tier, passed count, per-check results, and any enhancements.
            """
            ctx = score_context_factory(ticker)
            result = scoring_framework.score(ctx, subject=ticker)
            response = format_structured(result)
            response["disclaimer"] = disclaimer
            response = _apply_filters("score_asset", response, filters, {})
            return json.dumps(response, indent=2)

    # ----------------------- Durability-layer classification -----------------------
    # Pure compute over the published EMF layer maps — no provider, no upstream —
    # so it registers in every profile, including a local demo.

    @mcp.tool(annotations=_RO_CLOSED)
    def classify_layer(ticker: str, sector: str = "", industry: str = "") -> str:
        """Classify an asset into its durability layer (L1 Foundation .. L7 Catalyst).

        The layer is the structural half of the scoring framework: it sets the λ
        (decay-constant) ceiling the durability score tests against and the
        target portfolio weight each macro regime assigns to the asset.

        Args:
            ticker: Asset identifier (e.g. "NVDA", "BTC-USD", "XLE").
            sector: Optional GICS-style sector (e.g. "Industrials"). Only used
                when the ticker is not an explicit or asset-class map hit.
            industry: Optional industry (e.g. "Semiconductors"), same.

        Returns the layer code and display name, its durability horizon, the λ
        ceiling that applies, the layer's target weight in each of the five
        regimes, and — the point of the tool — which rule decided the
        classification (explicit ticker map, asset-class route, sector/industry
        keyword, or sector default). An asset that cannot be positively
        classified returns layer "UNCLASSIFIED"; it is never defaulted to a
        layer. Read-only, no market data fetched. Educational, not advice.
        """
        symbol = (ticker or "").strip()
        if not symbol:
            return _err("classify_layer", "ticker must not be empty", filters, disclaimer)
        return _ok(
            "classify_layer",
            describe_layer(symbol, sector=sector or None, industry=industry or None),
            filters,
            disclaimer,
        )

    # ---------------------- Market / macro / DeFi / options ----------------------

    if demo_profile:
        _register_demo_options_tools(mcp, disclaimer, filters)
    else:
        if market is not None:
            _register_market_tools(mcp, market, disclaimer, filters)
            _register_equity_options_tools(mcp, market, disclaimer, filters)
        if mboum_options is not None:
            _register_equity_option_chain_tools(mcp, mboum_options, disclaimer, filters)
        if macro is not None:
            _register_economic_tools(mcp, macro, disclaimer, filters)
        if deribit is not None:
            _register_crypto_options_tools(mcp, deribit, disclaimer, filters, regime_engine)
        if defillama is not None:
            _register_defi_tools(mcp, defillama, disclaimer, filters)

    # Caller-supplied tools (e.g. the planning gateway). Registered generically
    # so this scaffold never imports a specific deployment's tool layer. All are
    # read-only educational tools.
    if not demo_profile:
        for tool_name, tool_description, tool_fn in extra_tools:
            mcp.tool(tool_fn, name=tool_name, description=tool_description, annotations=_RO_OPEN)

    @mcp.tool(annotations=_RO_CLOSED)
    def health() -> str:
        """Per-upstream health for nexus-core. Call this first if a data tool errors —
        it reports which upstreams (market quotes, FRED, Deribit, DefiLlama) are
        available so you can route around a degraded source."""
        upstreams: dict[str, Any] = {}
        if market is not None:
            try:
                upstreams["market_quotes"] = {
                    "status": "ok" if market.get_quote("SPY") is not None else "no_data"
                }
            except Exception:  # pragma: no cover — best-effort probe
                logger.exception("health: market probe failed")
                upstreams["market_quotes"] = {"status": "error"}
            usage_fn = getattr(market, "usage_report", None)
            if callable(usage_fn):
                with contextlib.suppress(Exception):  # pragma: no cover — best-effort
                    upstreams["market_usage"] = usage_fn()
        if macro is not None:
            upstreams["fred"] = {"configured": bool(macro.is_configured())}
        if deribit is not None:
            try:
                upstreams["crypto_options"] = {"currencies": list(deribit.supported_currencies())}
            except Exception:  # pragma: no cover
                upstreams["crypto_options"] = {"status": "error"}
        if mboum_options is not None:
            upstreams["equity_option_chains"] = {"configured": bool(mboum_options.is_configured())}
        if defillama is not None:
            upstreams["defi"] = {"status": "configured"}
        return _ok(
            "health",
            {"service": "nexus-core", "version": __version__, "upstreams": upstreams},
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_CLOSED)
    def describe() -> str:
        """Self-orientation: the tool catalog by category, symbology rules, and the
        planning contract version. Read this to learn how to address assets — the
        same coin uses different ids per tool (see ``symbology``)."""
        described_contract_versions = (
            {}
            if demo_profile
            else {"planning": PLANNING_CONTRACT_VERSION, **(contract_versions or {})}
        )
        categories = (
            {
                "options": ["option_price", "collar_book"],
                "scoring": ["classify_layer"],
                "meta": ["health", "describe"],
            }
            if demo_profile
            else {
                "regime": ["current_regime", "regime_signals"],
                "scoring": ["score_asset", "classify_layer"],
                "market": ["get_quote", "get_quotes", "get_price_history"],
                "economic": ["get_economic_series"],
                "options": [
                    "option_price",
                    "covered_call",
                    "cash_secured_put",
                    "collar",
                    "equity_collar_screen",
                    "collar_book",
                    "equity_option_expirations",
                    "equity_option_chain",
                ],
                "crypto_options": [
                    "crypto_option_instruments",
                    "crypto_option_ticker",
                    "crypto_covered_call",
                    "crypto_covered_call_chain",
                    "crypto_iv_term_structure",
                    "crypto_vol_skew",
                    "crypto_protective_put",
                    "crypto_collar",
                    "crypto_regime_overwrite",
                    "crypto_covered_call_ladder",
                    "crypto_option_roll",
                    "crypto_options_book_mtm",
                    "crypto_options_scenario",
                ],
                "defi": ["defi_protocols", "defi_protocol", "defi_chains"],
                **described_extra_categories,
                "meta": ["health", "describe"],
            }
        )
        return _ok(
            "describe",
            {
                "service": "nexus-core",
                "tool_profile": "demo" if demo_profile else "full",
                "purpose": "Educational/research financial analysis. Not advice.",
                "categories": categories,
                "symbology": {
                    "equities_etfs_indices": "Yahoo ticker, e.g. AAPL, SPY, ^GSPC",
                    "crypto_quotes": "CoinGecko coin id, e.g. bitcoin, ethereum, solana (NOT BTC-USD)",
                    "crypto_scoring": "Yahoo-style pair for score_asset, e.g. BTC-USD",
                    "crypto_options": "Deribit code, e.g. BTC, ETH, SOL, XRP, TRX, AVAX",
                    "fred_series": "FRED series id, e.g. DGS10, DFII10, DTWEXBGS",
                },
                "planning_contract_version": PLANNING_CONTRACT_VERSION,
                "contract_versions": described_contract_versions,
            },
            filters,
            disclaimer,
        )

    return mcp


# ----------------------------------------------------------------------
# Tool-group registration (market / macro / DeFi / options) — all read-only,
# educational, and composed over the engines/providers. Every response carries
# the disclaimer and runs through the configured ResponseFilters.
# ----------------------------------------------------------------------


def _ok(tool: str, payload: dict[str, Any], filters: list[ResponseFilter], disclaimer: str) -> str:
    return json.dumps(
        _apply_filters(tool, {**payload, "disclaimer": disclaimer}, filters, {}), indent=2
    )


def _err(tool: str, message: str, filters: list[ResponseFilter], disclaimer: str) -> str:
    return json.dumps(
        _apply_filters(tool, {"error": message, "disclaimer": disclaimer}, filters, {}), indent=2
    )


def _validate_option_inputs(
    *,
    spot: float | None = None,
    strike: float | None = None,
    days: int | None = None,
    volatility: float | None = None,
    min_days: int = 0,
) -> str | None:
    """Return an error message if any option input is out of range, else ``None``.

    Preserves the valid Black-Scholes limits: ``days == 0`` (expiry-day intrinsic)
    and ``volatility == 0`` (zero-vol forward intrinsic) stay allowed; only
    negative / non-positive / oversized values are rejected. ``min_days=1`` is
    used for the overlay tools, whose annualized figures divide by the tenor.
    """
    if spot is not None and spot <= 0.0:
        return f"spot must be > 0 (got {spot})"
    if strike is not None and strike <= 0.0:
        return f"strike must be > 0 (got {strike})"
    if days is not None and (days < min_days or days > _MAX_OPTION_DAYS):
        return f"days must be in [{min_days}, {_MAX_OPTION_DAYS}] (got {days})"
    if volatility is not None and volatility < 0.0:
        return f"volatility must be >= 0 (got {volatility})"
    return None


def _register_demo_options_tools(
    mcp: FastMCP, disclaimer: str, filters: list[ResponseFilter]
) -> None:
    """Register local MCP tools that never call live data providers."""

    @mcp.tool(annotations=_RO_CLOSED)
    def option_price(
        spot: float, strike: float, days: int, volatility: float, kind: str = "call"
    ) -> str:
        """Educational Black-Scholes price + Greeks over caller-supplied inputs. Not advice."""
        bad = _validate_option_inputs(spot=spot, strike=strike, days=days, volatility=volatility)
        if bad is not None:
            return _err("option_price", bad, filters, disclaimer)
        k: OptionKind = "call"
        if str(kind).lower().startswith("p"):
            k = "put"
        t = days / 365.0
        return _ok(
            "option_price",
            {
                "spot": spot,
                "strike": strike,
                "days": days,
                "kind": k,
                "price": round(bs_price(spot, strike, t, 0.04, volatility, k), 4),
                "greeks": asdict(greeks(spot, strike, t, 0.04, volatility, k)),
            },
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_CLOSED)
    def collar_book(
        positions: list[dict[str, Any]],
        notional_target: float = 1_000_000.0,
        n_positions_target: int = 15,
        n_positions_min: int = 12,
        n_positions_max: int = 25,
        max_position_weight_pct: float = 12.0,
        max_sector_weight_pct: float = 25.0,
    ) -> str:
        """Assemble a collar-book worksheet from caller-supplied candidates.

        No market data is fetched. Each position supplies its own spot, DTE,
        midpoint net credit, and optional executable pricing. Not advice.
        """
        if not isinstance(positions, list) or not positions:
            return _err("collar_book", "'positions' must be a non-empty list", filters, disclaimer)
        if len(positions) > _COLLAR_BOOK_MAX_POSITIONS:
            return _err(
                "collar_book",
                f"'positions' accepts at most {_COLLAR_BOOK_MAX_POSITIONS} entries",
                filters,
                disclaimer,
            )
        if not _COLLAR_BOOK_NOTIONAL_MIN <= notional_target <= _COLLAR_BOOK_NOTIONAL_MAX:
            return _err(
                "collar_book",
                f"notional_target must be in [{_COLLAR_BOOK_NOTIONAL_MIN:.0f}, "
                f"{_COLLAR_BOOK_NOTIONAL_MAX:.0f}]",
                filters,
                disclaimer,
            )
        for key, value in (
            ("n_positions_min", n_positions_min),
            ("n_positions_max", n_positions_max),
            ("n_positions_target", n_positions_target),
        ):
            if not _COLLAR_BOOK_N_MIN <= value <= _COLLAR_BOOK_N_MAX:
                return _err(
                    "collar_book",
                    f"{key} must be in [{_COLLAR_BOOK_N_MIN}, {_COLLAR_BOOK_N_MAX}]",
                    filters,
                    disclaimer,
                )
        if n_positions_min > n_positions_max:
            return _err(
                "collar_book",
                "n_positions_min must be <= n_positions_max",
                filters,
                disclaimer,
            )
        for key, weight in (
            ("max_position_weight_pct", max_position_weight_pct),
            ("max_sector_weight_pct", max_sector_weight_pct),
        ):
            if not _COLLAR_BOOK_WEIGHT_MIN <= weight <= _COLLAR_BOOK_WEIGHT_MAX:
                return _err(
                    "collar_book",
                    f"{key} must be in [{_COLLAR_BOOK_WEIGHT_MIN:.0f}, "
                    f"{_COLLAR_BOOK_WEIGHT_MAX:.0f}]",
                    filters,
                    disclaimer,
                )
        parsed, err = _parse_collar_book_positions(positions)
        if err is not None:
            return _err("collar_book", err, filters, disclaimer)
        result = assemble_collar_book(
            parsed,
            notional_target=notional_target,
            n_positions_min=n_positions_min,
            n_positions_max=n_positions_max,
            n_positions_target=n_positions_target,
            max_position_weight_pct=max_position_weight_pct,
            max_sector_weight_pct=max_sector_weight_pct,
        )
        return _ok(
            "collar_book",
            {
                "basis": "advisor_research_worksheet",
                "book": asdict(result),
                "count": len(parsed),
            },
            filters,
            disclaimer,
        )


def _annualized_vol(market: MarketDataProvider, symbol: str) -> float:
    """Annualized volatility from ~90d of daily closes; 0.30 fallback."""
    import math
    import statistics

    try:
        bars = market.get_price_history(symbol, days=90, interval="1d")
    except Exception:  # pragma: no cover — provider best-effort
        return 0.30
    closes = [float(b.close) for b in bars if getattr(b, "close", None)]
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i - 1] > 0]
    if len(rets) < 10:
        return 0.30
    return statistics.pstdev(rets) * math.sqrt(252.0)


def _register_market_tools(
    mcp: FastMCP, market: MarketDataProvider, disclaimer: str, filters: list[ResponseFilter]
) -> None:
    @mcp.tool(annotations=_RO_OPEN)
    def get_quote(symbol: str) -> str:
        """Latest quote for a stock, ETF, index, or crypto coin id (e.g. AAPL, SPY, bitcoin)."""
        quote = market.get_quote(symbol)
        if quote is None:
            return _err(
                "get_quote",
                f"No quote available for '{symbol}'. Use a ticker (AAPL, SPY) "
                "or a CoinGecko coin id (bitcoin, ethereum).",
                filters,
                disclaimer,
            )
        return _ok("get_quote", {"quote": asdict(quote)}, filters, disclaimer)

    @mcp.tool(annotations=_RO_OPEN)
    def get_quotes(symbols: list[str]) -> str:
        """Latest quotes for up to 25 symbols in one call (stocks, ETFs, indices,
        crypto coin ids). Cuts round-trips for multi-name workflows."""
        quotes: dict[str, Any] = {}
        errors: dict[str, str] = {}
        for symbol in symbols[:25]:
            quote = market.get_quote(symbol)
            if quote is None:
                errors[symbol] = "no_data"
            else:
                quotes[symbol] = asdict(quote)
        return _ok("get_quotes", {"quotes": quotes, "errors": errors}, filters, disclaimer)

    @mcp.tool(annotations=_RO_OPEN)
    def get_price_history(symbol: str, days: int = 365) -> str:
        """OHLCV price history covering roughly ``days`` days for a symbol."""
        bars = market.get_price_history(symbol, days=days, interval="1d")
        if not bars:
            return _err("get_price_history", f"No history for '{symbol}'", filters, disclaimer)
        return _ok(
            "get_price_history",
            {"symbol": symbol, "days": days, "bars": [asdict(b) for b in bars]},
            filters,
            disclaimer,
        )


def _register_economic_tools(
    mcp: FastMCP, macro: MacroDataProvider, disclaimer: str, filters: list[ResponseFilter]
) -> None:
    @mcp.tool(annotations=_RO_OPEN)
    def get_economic_series(series_id: str) -> str:
        """Latest value for a FRED economic series (e.g. DGS10, DFII10, DTWEXBGS)."""
        if not macro.is_configured():
            return _err(
                "get_economic_series",
                "Economic data unavailable: the server has no FRED_API_KEY configured.",
                filters,
                disclaimer,
            )
        observation = macro.get_series_observation(series_id)
        if observation is None:
            return _err("get_economic_series", f"No data for '{series_id}'", filters, disclaimer)
        value, as_of = observation
        return _ok(
            "get_economic_series",
            {"series_id": series_id, "value": value, "as_of": as_of, "source": "FRED"},
            filters,
            disclaimer,
        )


def _register_equity_options_tools(
    mcp: FastMCP, market: MarketDataProvider, disclaimer: str, filters: list[ResponseFilter]
) -> None:
    @mcp.tool(annotations=_RO_CLOSED)
    def option_price(
        spot: float, strike: float, days: int, volatility: float, kind: str = "call"
    ) -> str:
        """Educational Black-Scholes price + Greeks. ``kind``: 'call' or 'put'. Not advice."""
        bad = _validate_option_inputs(spot=spot, strike=strike, days=days, volatility=volatility)
        if bad is not None:
            return _err("option_price", bad, filters, disclaimer)
        k: OptionKind = "call"
        if str(kind).lower().startswith("p"):
            k = "put"
        t = days / 365.0
        return _ok(
            "option_price",
            {
                "spot": spot,
                "strike": strike,
                "days": days,
                "kind": k,
                "price": round(bs_price(spot, strike, t, 0.04, volatility, k), 4),
                "greeks": asdict(greeks(spot, strike, t, 0.04, volatility, k)),
            },
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def covered_call(symbol: str, strike: float, days: int) -> str:
        """Educational covered-call overlay illustration on a public ticker (live spot). Not advice."""
        bad = _validate_option_inputs(strike=strike, days=days, min_days=1)
        if bad is not None:
            return _err("covered_call", bad, filters, disclaimer)
        quote = market.get_quote(symbol)
        if quote is None:
            return _err("covered_call", f"No quote for '{symbol}'", filters, disclaimer)
        result = covered_call_overlay(
            quote.price, strike, days, None, sigma=_annualized_vol(market, symbol)
        )
        return _ok(
            "covered_call",
            {"symbol": symbol, "spot": quote.price, **asdict(result)},
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def cash_secured_put(symbol: str, strike: float, days: int) -> str:
        """Educational cash-secured-put overlay illustration on a public ticker. Not advice."""
        bad = _validate_option_inputs(strike=strike, days=days, min_days=1)
        if bad is not None:
            return _err("cash_secured_put", bad, filters, disclaimer)
        quote = market.get_quote(symbol)
        if quote is None:
            return _err("cash_secured_put", f"No quote for '{symbol}'", filters, disclaimer)
        result = cash_secured_put_overlay(
            quote.price, strike, days, None, sigma=_annualized_vol(market, symbol)
        )
        return _ok(
            "cash_secured_put",
            {"symbol": symbol, "spot": quote.price, **asdict(result)},
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def collar(symbol: str, put_strike: float, call_strike: float, days: int) -> str:
        """Educational protective-collar overlay illustration on a public ticker. Not advice."""
        bad = _validate_option_inputs(
            strike=put_strike, days=days, min_days=1
        ) or _validate_option_inputs(strike=call_strike, days=days, min_days=1)
        if bad is not None:
            return _err("collar", bad, filters, disclaimer)
        quote = market.get_quote(symbol)
        if quote is None:
            return _err("collar", f"No quote for '{symbol}'", filters, disclaimer)
        result = collar_overlay(
            quote.price,
            put_strike,
            call_strike,
            days,
            None,
            None,
            sigma=_annualized_vol(market, symbol),
        )
        return _ok(
            "collar", {"symbol": symbol, "spot": quote.price, **asdict(result)}, filters, disclaimer
        )

    @mcp.tool(annotations=_RO_OPEN)
    def equity_collar_screen(
        positions: list[dict[str, Any]],
        put_otm_pct: float = 15.0,
        call_min_otm_pct: float = 1.0,
        target_call_delta: float = 0.30,
        risk_free_rate: float = 0.04,
    ) -> str:
        """Batch educational collar screen over up to 25 public tickers. Each
        position is {symbol, expiry_days, spot?, sigma?, dividend_yield?}; spot is
        fetched live and sigma estimated when omitted. Premiums are THEORETICAL
        dividend-aware Black-Scholes values; results rank net-credit first, then by
        total annualized income. Not advice."""
        if not isinstance(positions, list) or not positions:
            return _err(
                "equity_collar_screen", "'positions' must be a non-empty list", filters, disclaimer
            )
        if len(positions) > _COLLAR_SCREEN_MAX_POSITIONS:
            return _err(
                "equity_collar_screen",
                f"'positions' accepts at most {_COLLAR_SCREEN_MAX_POSITIONS} entries",
                filters,
                disclaimer,
            )
        if not 0.0 < put_otm_pct < 100.0:
            return _err(
                "equity_collar_screen", "put_otm_pct must be in (0, 100)", filters, disclaimer
            )
        if not 0.0 <= call_min_otm_pct < 100.0:
            return _err(
                "equity_collar_screen", "call_min_otm_pct must be in [0, 100)", filters, disclaimer
            )
        if not 0.0 < target_call_delta < 1.0:
            return _err(
                "equity_collar_screen", "target_call_delta must be in (0, 1)", filters, disclaimer
            )
        parsed: list[CollarScreenPosition] = []
        for entry in positions:
            if not isinstance(entry, dict):
                return _err(
                    "equity_collar_screen", "each position must be an object", filters, disclaimer
                )
            symbol = entry.get("symbol")
            if not isinstance(symbol, str) or not symbol.strip():
                return _err(
                    "equity_collar_screen",
                    "position 'symbol' must be a non-empty string",
                    filters,
                    disclaimer,
                )
            expiry_days = entry.get("expiry_days")
            if isinstance(expiry_days, bool) or not isinstance(expiry_days, int):
                return _err(
                    "equity_collar_screen",
                    "position 'expiry_days' must be a whole number",
                    filters,
                    disclaimer,
                )
            bad = _validate_option_inputs(days=expiry_days, min_days=1)
            if bad is not None:
                return _err("equity_collar_screen", bad, filters, disclaimer)
            spot, err = _position_opt_num(entry, "spot")
            if err is None and spot is not None and spot <= 0.0:
                err = "position 'spot' must be > 0 when supplied"
            if err is not None:
                return _err("equity_collar_screen", err, filters, disclaimer)
            sigma, err = _position_opt_num(entry, "sigma")
            if err is None and sigma is not None and sigma <= 0.0:
                err = "position 'sigma' must be > 0 when supplied"
            if err is not None:
                return _err("equity_collar_screen", err, filters, disclaimer)
            dividend_yield, err = _position_opt_num(entry, "dividend_yield")
            if err is None and dividend_yield is not None and not 0.0 <= dividend_yield < 1.0:
                err = "position 'dividend_yield' must be a decimal fraction in [0, 1) when supplied"
            if err is not None:
                return _err("equity_collar_screen", err, filters, disclaimer)
            if spot is None:
                quote = market.get_quote(symbol)
                if quote is None:
                    return _err(
                        "equity_collar_screen", f"No quote for '{symbol}'", filters, disclaimer
                    )
                spot = float(quote.price)
            parsed.append(
                CollarScreenPosition(
                    symbol=symbol,
                    spot=spot,
                    sigma=sigma if sigma is not None else _annualized_vol(market, symbol),
                    expiry_days=expiry_days,
                    dividend_yield=dividend_yield if dividend_yield is not None else 0.0,
                )
            )
        results = screen_collars(
            parsed,
            put_otm_pct=put_otm_pct,
            call_min_otm_pct=call_min_otm_pct,
            target_call_delta=target_call_delta,
            risk_free_rate=risk_free_rate,
        )
        return _ok(
            "equity_collar_screen",
            {"screen": [asdict(r) for r in results], "count": len(results)},
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_CLOSED)
    def collar_book(
        positions: list[dict[str, Any]],
        notional_target: float = 1_000_000.0,
        n_positions_target: int = 15,
        n_positions_min: int = 12,
        n_positions_max: int = 25,
        max_position_weight_pct: float = 12.0,
        max_sector_weight_pct: float = 25.0,
    ) -> str:
        """Assemble a multi-name collar BOOK from up to 50 pre-screened candidates.

        An ADVISOR RESEARCH WORKSHEET (basis: advisor_research_worksheet): sizes
        whole-contract positions against a notional target with per-position and
        per-sector caps and reports the arithmetic — deployed notional, cash
        residual, income, capital-weighted floor/cap, and explicit exclusions.
        Each position is {symbol, spot, dte, net_credit, dividend_income_window?,
        score?, sector?, expiration?, put_strike?, call_strike?, floor_pct?,
        cap_pct?, executable_net_credit?, call_bid?, put_ask?}; dollar inputs
        are per share. Executable pricing uses bid-side call and ask-side put
        when supplied. Places no orders and produces no execution instructions.
        Not advice."""
        if not isinstance(positions, list) or not positions:
            return _err("collar_book", "'positions' must be a non-empty list", filters, disclaimer)
        if len(positions) > _COLLAR_BOOK_MAX_POSITIONS:
            return _err(
                "collar_book",
                f"'positions' accepts at most {_COLLAR_BOOK_MAX_POSITIONS} entries",
                filters,
                disclaimer,
            )
        if not _COLLAR_BOOK_NOTIONAL_MIN <= notional_target <= _COLLAR_BOOK_NOTIONAL_MAX:
            return _err(
                "collar_book",
                f"notional_target must be in [{_COLLAR_BOOK_NOTIONAL_MIN:.0f}, "
                f"{_COLLAR_BOOK_NOTIONAL_MAX:.0f}]",
                filters,
                disclaimer,
            )
        for key, value in (
            ("n_positions_min", n_positions_min),
            ("n_positions_max", n_positions_max),
            ("n_positions_target", n_positions_target),
        ):
            if not _COLLAR_BOOK_N_MIN <= value <= _COLLAR_BOOK_N_MAX:
                return _err(
                    "collar_book",
                    f"{key} must be in [{_COLLAR_BOOK_N_MIN}, {_COLLAR_BOOK_N_MAX}]",
                    filters,
                    disclaimer,
                )
        if n_positions_min > n_positions_max:
            return _err(
                "collar_book",
                "n_positions_min must be <= n_positions_max",
                filters,
                disclaimer,
            )
        for key, weight in (
            ("max_position_weight_pct", max_position_weight_pct),
            ("max_sector_weight_pct", max_sector_weight_pct),
        ):
            if not _COLLAR_BOOK_WEIGHT_MIN <= weight <= _COLLAR_BOOK_WEIGHT_MAX:
                return _err(
                    "collar_book",
                    f"{key} must be in [{_COLLAR_BOOK_WEIGHT_MIN:.0f}, "
                    f"{_COLLAR_BOOK_WEIGHT_MAX:.0f}]",
                    filters,
                    disclaimer,
                )
        parsed, err = _parse_collar_book_positions(positions)
        if err is not None:
            return _err("collar_book", err, filters, disclaimer)
        result = assemble_collar_book(
            parsed,
            notional_target=notional_target,
            n_positions_min=n_positions_min,
            n_positions_max=n_positions_max,
            n_positions_target=n_positions_target,
            max_position_weight_pct=max_position_weight_pct,
            max_sector_weight_pct=max_sector_weight_pct,
        )
        return _ok(
            "collar_book",
            {
                "basis": "advisor_research_worksheet",
                "book": asdict(result),
                "count": len(positions),
            },
            filters,
            disclaimer,
        )


def _parse_collar_book_positions(
    positions: list[dict[str, Any]],
) -> tuple[list[CollarBookPosition], str | None]:
    """Parse collar-book position entries: ``(parsed, error)``.

    ``symbol``, ``spot``, ``dte``, and ``net_credit`` are required; type errors
    return an error string. Degenerate VALUES (``spot <= 0``, ``dte <= 0``)
    pass through — the engine excludes them with a structured reason.
    """
    parsed: list[CollarBookPosition] = []
    for entry in positions:
        if not isinstance(entry, dict):
            return [], "each position must be an object"
        symbol = entry.get("symbol")
        if not isinstance(symbol, str) or not symbol.strip():
            return [], "position 'symbol' must be a non-empty string"
        spot, err = _position_opt_num(entry, "spot")
        if err is None and spot is None:
            err = "position 'spot' must be a number"
        if err is not None:
            return [], err
        dte = entry.get("dte")
        if isinstance(dte, bool) or not isinstance(dte, int):
            return [], "position 'dte' must be a whole number"
        net_credit, err = _position_opt_num(entry, "net_credit")
        if err is None and net_credit is None:
            err = "position 'net_credit' must be a number"
        if err is not None:
            return [], err
        optional: dict[str, float | None] = {}
        for key in (
            "dividend_income_window",
            "score",
            "put_strike",
            "call_strike",
            "floor_pct",
            "cap_pct",
            "executable_net_credit",
            "call_bid",
            "put_ask",
        ):
            optional[key], err = _position_opt_num(entry, key)
            if err is not None:
                return [], err
        strings: dict[str, str | None] = {}
        for key in ("sector", "expiration"):
            value = entry.get(key)
            if value is not None and not isinstance(value, str):
                return [], f"position '{key}' must be a string or omitted"
            strings[key] = value
        dividend = optional["dividend_income_window"]
        parsed.append(
            CollarBookPosition(
                symbol=symbol,
                spot=spot if spot is not None else 0.0,
                dte=dte,
                net_credit=net_credit if net_credit is not None else 0.0,
                dividend_income_window=0.0 if dividend is None else dividend,
                score=optional["score"],
                sector=strings["sector"],
                expiration=strings["expiration"],
                put_strike=optional["put_strike"],
                call_strike=optional["call_strike"],
                floor_pct=optional["floor_pct"],
                cap_pct=optional["cap_pct"],
                executable_net_credit=optional["executable_net_credit"],
                call_bid=optional["call_bid"],
                put_ask=optional["put_ask"],
            )
        )
    return parsed, None


def _position_opt_num(entry: dict[str, Any], key: str) -> tuple[float | None, str | None]:
    """Optional numeric field from a collar-screen position: ``(value, error)``."""
    value = entry.get(key)
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f"position '{key}' must be a number or omitted"
    return float(value), None


def _register_equity_option_chain_tools(
    mcp: FastMCP, mboum: MboumOptionsClient, disclaimer: str, filters: list[ResponseFilter]
) -> None:
    """Equity option chain tools (MBOUM). Validation mirrors the REST routes."""

    def _bad_symbol(symbol: Any) -> bool:
        return not isinstance(symbol, str) or not _EQUITY_SYMBOL_RE.fullmatch(symbol)

    def _unconfigured(tool: str) -> str:
        return _err(
            tool,
            "Equity option chain data unavailable: the server has no MBOUM_API_KEY configured.",
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def equity_option_expirations(symbol: str) -> str:
        """Listed option expiration dates (weekly + monthly buckets) for a stock/ETF
        ticker, e.g. AAPL. Feed one date into equity_option_chain. Public vendor
        (MBOUM) market data — educational, not advice."""
        if _bad_symbol(symbol):
            return _err(
                "equity_option_expirations",
                "symbol must be a ticker of 1-10 letters/digits/./-",
                filters,
                disclaimer,
            )
        if not mboum.is_configured():
            return _unconfigured("equity_option_expirations")
        sym = symbol.upper()
        try:
            expirations = mboum.list_expirations(sym)
        except Exception:  # pragma: no cover — provider already degrades to None
            logger.exception("equity_option_expirations failed for %s", sym)
            expirations = None
        if expirations is None:
            return _err(
                "equity_option_expirations",
                "upstream equity option data unavailable",
                filters,
                disclaimer,
            )
        if not any(expirations.values()):
            return _err(
                "equity_option_expirations",
                f"No listed option expirations for '{sym}'",
                filters,
                disclaimer,
            )
        return _ok(
            "equity_option_expirations",
            {"symbol": sym, "expirations": expirations},
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def equity_option_chain(symbol: str, expiration: str) -> str:
        """Normalized equity option chain (calls + puts, sorted by strike) for ONE
        expiration (YYYY-MM-DD, from equity_option_expirations) — bid/ask/mid/last,
        volume, open interest, iv (decimal fraction), delta. The expiration is
        required so a call never pulls the full multi-expiry board. Public vendor
        (MBOUM) market data — educational, not advice."""
        if _bad_symbol(symbol):
            return _err(
                "equity_option_chain",
                "symbol must be a ticker of 1-10 letters/digits/./-",
                filters,
                disclaimer,
            )
        try:
            exp = datetime.strptime(str(expiration), "%Y-%m-%d").date().isoformat()
        except ValueError:
            return _err(
                "equity_option_chain",
                "expiration must be a calendar date in YYYY-MM-DD format",
                filters,
                disclaimer,
            )
        if not mboum.is_configured():
            return _unconfigured("equity_option_chain")
        sym = symbol.upper()
        try:
            chain = mboum.get_chain(sym, exp)
        except Exception:  # pragma: no cover — provider already degrades to None
            logger.exception("equity_option_chain failed for %s %s", sym, exp)
            chain = None
        if chain is None:
            return _err(
                "equity_option_chain",
                "upstream equity option data unavailable",
                filters,
                disclaimer,
            )
        if not chain.calls and not chain.puts:
            return _err(
                "equity_option_chain",
                f"No option chain for '{sym}' at expiration {exp}",
                filters,
                disclaimer,
            )
        return _ok(
            "equity_option_chain",
            {
                "symbol": sym,
                "expiration": exp,
                "count": {"calls": len(chain.calls), "puts": len(chain.puts)},
                "calls": [asdict(q) for q in chain.calls],
                "puts": [asdict(q) for q in chain.puts],
            },
            filters,
            disclaimer,
        )


def _register_crypto_options_tools(
    mcp: FastMCP,
    deribit: DeribitClient,
    disclaimer: str,
    filters: list[ResponseFilter],
    regime_engine: RegimeEngine | None = None,
) -> None:
    @mcp.tool(annotations=_RO_OPEN)
    def crypto_option_instruments(currency: str) -> str:
        """Listed crypto option instruments — BTC/ETH/SOL/XRP/TRX/AVAX (Deribit)."""
        cur = currency.upper()
        supported = deribit.supported_currencies()
        if cur not in supported:
            return _err(
                "crypto_option_instruments",
                f"Unsupported '{currency}' ({'/'.join(supported)})",
                filters,
                disclaimer,
            )
        try:
            instruments = deribit.list_option_instruments(cur)
        except Exception:
            logger.exception("crypto_option_instruments failed for %s", cur)
            return _err(
                "crypto_option_instruments",
                "upstream options data unavailable",
                filters,
                disclaimer,
            )
        return _ok(
            "crypto_option_instruments",
            {
                "currency": cur,
                "count": len(instruments),
                "instruments": [asdict(i) for i in instruments],
            },
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def crypto_option_ticker(instrument_name: str) -> str:
        """Mark price, implied vol + Greeks for a Deribit option instrument."""
        try:
            ticker = deribit.get_option_ticker(instrument_name)
        except Exception:
            logger.exception("crypto_option_ticker failed for %s", instrument_name)
            return _err(
                "crypto_option_ticker", "upstream options data unavailable", filters, disclaimer
            )
        if ticker is None:
            return _err(
                "crypto_option_ticker", f"No ticker for '{instrument_name}'", filters, disclaimer
            )
        return _ok("crypto_option_ticker", asdict(ticker), filters, disclaimer)

    def _spot_settlement(currency: str) -> tuple[str, float, Settlement] | None:
        cur = currency.upper()
        model = deribit.settlement_model(cur)
        if model is None:
            return None
        spot = deribit.get_index_price(cur)
        if spot is None or spot <= 0:
            return None
        return cur, spot, ("inverse" if model == "inverse" else "linear")

    def _call_chain(cur: str, spot: float, max_days: int, limit: int = 24) -> list[ChainQuote]:
        """Bounded OTM-call chain for a currency (≤``limit`` nearest-the-money tickers)."""
        now_ms = time.time() * 1000.0
        candidates: list[tuple[Any, int]] = []
        for ins in deribit.list_option_instruments(cur):
            if (ins.option_type or "").lower() != "call":
                continue
            if ins.strike is None or ins.expiration_timestamp is None or ins.strike <= spot:
                continue
            d = (ins.expiration_timestamp - now_ms) / 86_400_000.0
            if 0 < d <= max(max_days, 1):
                candidates.append((ins, int(round(d))))
        candidates.sort(key=lambda c: abs(c[0].strike - spot))
        quotes: list[ChainQuote] = []
        for ins, d in candidates[:limit]:
            tk = deribit.get_option_ticker(ins.instrument_name)
            quotes.append(
                ChainQuote(
                    instrument_name=ins.instrument_name,
                    kind="call",
                    strike=float(cast(float, ins.strike)),
                    expiry_days=d,
                    premium=tk.mark_price if tk else None,
                    delta=tk.delta if tk else None,
                    mark_iv=tk.mark_iv if tk else None,
                )
            )
        return quotes

    def _skew_chain(
        cur: str, spot: float, target_days: int, limit: int = 40
    ) -> tuple[list[ChainQuote], int | None]:
        """Single-expiry near-ATM→OTM call chain for the vol skew (nearest tenor)."""
        now_ms = time.time() * 1000.0
        by_expiry: list[tuple[Any, int]] = []
        for ins in deribit.list_option_instruments(cur):
            if (ins.option_type or "").lower() != "call" or ins.strike is None:
                continue
            if ins.expiration_timestamp is None or not (0.9 * spot <= ins.strike <= 2.0 * spot):
                continue
            d = (ins.expiration_timestamp - now_ms) / 86_400_000.0
            if d > 0:
                by_expiry.append((ins, int(round(d))))
        if not by_expiry:
            return [], None
        expiry = min({d for _, d in by_expiry}, key=lambda d: abs(d - target_days))
        at_expiry = sorted(
            (ins for ins, d in by_expiry if d == expiry),
            key=lambda i: abs(cast(float, i.strike) - spot),
        )
        quotes: list[ChainQuote] = []
        for ins in at_expiry[:limit]:
            tk = deribit.get_option_ticker(ins.instrument_name)
            quotes.append(
                ChainQuote(
                    instrument_name=ins.instrument_name,
                    kind="call",
                    strike=float(cast(float, ins.strike)),
                    expiry_days=expiry,
                    premium=tk.mark_price if tk else None,
                    delta=tk.delta if tk else None,
                    mark_iv=tk.mark_iv if tk else None,
                )
            )
        return quotes, expiry

    @mcp.tool(annotations=_RO_OPEN)
    def crypto_vol_skew(currency: str, target_days: int = 30) -> str:
        """Call-side vol skew (IV + vega by strike) for a crypto at the nearest expiry to target_days — which strike is richest to write + the 25Δ call skew. Live chain from Deribit. Not advice."""
        cur = currency.upper()
        try:
            resolved = _spot_settlement(cur)
            if resolved is None:
                return _err(
                    "crypto_vol_skew",
                    f"Unsupported or unpriced '{currency}' ({'/'.join(deribit.supported_currencies())})",
                    filters,
                    disclaimer,
                )
            _, spot, settlement = resolved
            quotes, expiry = _skew_chain(cur, spot, target_days)
        except Exception:
            logger.exception("crypto_vol_skew failed for %s", cur)
            return _err("crypto_vol_skew", "upstream options data unavailable", filters, disclaimer)
        if not quotes or expiry is None:
            return _err(
                "crypto_vol_skew", f"no call chain available for '{cur}'", filters, disclaimer
            )
        result = vol_skew(spot=spot, expiry_days=expiry, settlement=settlement, quotes=quotes)
        return _ok(
            "crypto_vol_skew",
            {"currency": cur, **asdict(result)},
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def crypto_covered_call(
        currency: str,
        strike: float,
        days: int,
        coins: float = 1.0,
        premium: float | None = None,
        iv: float | None = None,
    ) -> str:
        """Covered-call overwrite on a crypto treasury (BTC/ETH/SOL…): coin yield, cushion, assignment level — live spot from Deribit, inverse-settlement aware. Not advice."""
        cur = currency.upper()
        if days <= 0 or days > _MAX_OPTION_DAYS or strike <= 0 or coins <= 0:
            return _err(
                "crypto_covered_call",
                "strike/coins must be > 0 and days in [1, 1095]",
                filters,
                disclaimer,
            )
        try:
            resolved = _spot_settlement(cur)
        except Exception:
            logger.exception("crypto_covered_call spot lookup failed for %s", cur)
            return _err(
                "crypto_covered_call", "upstream options data unavailable", filters, disclaimer
            )
        if resolved is None:
            return _err(
                "crypto_covered_call",
                f"Unsupported or unpriced '{currency}' ({'/'.join(deribit.supported_currencies())})",
                filters,
                disclaimer,
            )
        _, spot, settlement = resolved
        result = _crypto_covered_call(
            spot=spot,
            strike=strike,
            expiry_days=days,
            settlement=settlement,
            coins=coins,
            premium=premium,
            iv=iv,
        )
        return _ok(
            "crypto_covered_call",
            {"currency": cur, "settlement": settlement, "spot": spot, **asdict(result)},
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def crypto_protective_put(
        currency: str,
        strike: float,
        days: int,
        coins: float = 1.0,
        premium: float | None = None,
        iv: float | None = None,
    ) -> str:
        """Protective put against a crypto holding (BTC/ETH/SOL…): floor, cost-of-protection, P(protection pays) — live spot from Deribit, inverse-settlement aware. Not advice."""
        if days <= 0 or days > _MAX_OPTION_DAYS or strike <= 0 or coins <= 0:
            return _err(
                "crypto_protective_put",
                "strike/coins must be > 0 and days in [1, 1095]",
                filters,
                disclaimer,
            )
        try:
            resolved = _spot_settlement(currency)
        except Exception:
            logger.exception("crypto_protective_put spot lookup failed for %s", currency)
            return _err(
                "crypto_protective_put", "upstream options data unavailable", filters, disclaimer
            )
        if resolved is None:
            return _err(
                "crypto_protective_put",
                f"Unsupported or unpriced '{currency}' ({'/'.join(deribit.supported_currencies())})",
                filters,
                disclaimer,
            )
        cur, spot, settlement = resolved
        result = _crypto_protective_put(
            spot=spot,
            strike=strike,
            expiry_days=days,
            settlement=settlement,
            coins=coins,
            premium=premium,
            iv=iv,
        )
        return _ok(
            "crypto_protective_put",
            {"currency": cur, "settlement": settlement, "spot": spot, **asdict(result)},
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def crypto_collar(
        currency: str,
        put_strike: float,
        call_strike: float,
        days: int,
        coins: float = 1.0,
        iv: float | None = None,
    ) -> str:
        """Protective collar (put floor + financing short call) on a crypto holding — net cost/credit, cap + floor, live spot from Deribit. Inverse-settlement aware. Not advice."""
        if (
            days <= 0
            or days > _MAX_OPTION_DAYS
            or put_strike <= 0
            or call_strike <= 0
            or coins <= 0
        ):
            return _err(
                "crypto_collar",
                "strikes/coins must be > 0 and days in [1, 1095]",
                filters,
                disclaimer,
            )
        try:
            resolved = _spot_settlement(currency)
        except Exception:
            logger.exception("crypto_collar spot lookup failed for %s", currency)
            return _err("crypto_collar", "upstream options data unavailable", filters, disclaimer)
        if resolved is None:
            return _err(
                "crypto_collar",
                f"Unsupported or unpriced '{currency}' ({'/'.join(deribit.supported_currencies())})",
                filters,
                disclaimer,
            )
        cur, spot, settlement = resolved
        result = _crypto_collar(
            spot=spot,
            put_strike=put_strike,
            call_strike=call_strike,
            expiry_days=days,
            settlement=settlement,
            coins=coins,
            iv=iv,
        )
        return _ok(
            "crypto_collar",
            {"currency": cur, "settlement": settlement, "spot": spot, **asdict(result)},
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def crypto_covered_call_chain(
        currency: str, max_days: int = 60, coins: float = 1.0, top: int = 10
    ) -> str:
        """Rank a crypto's live OTM calls by annualized covered-call yield (Deribit) — which strike/expiry to overwrite. Not advice."""
        cur = currency.upper()
        try:
            resolved = _spot_settlement(cur)
            if resolved is None:
                return _err(
                    "crypto_covered_call_chain",
                    f"Unsupported or unpriced '{currency}' ({'/'.join(deribit.supported_currencies())})",
                    filters,
                    disclaimer,
                )
            _, spot, settlement = resolved
            quotes = _call_chain(cur, spot, max_days)
        except Exception:
            logger.exception("crypto_covered_call_chain failed for %s", cur)
            return _err(
                "crypto_covered_call_chain",
                "upstream options data unavailable",
                filters,
                disclaimer,
            )
        ranked = rank_covered_calls(
            spot=spot, settlement=settlement, quotes=quotes, coins=coins, top=max(top, 1)
        )
        return _ok(
            "crypto_covered_call_chain",
            {
                "currency": cur,
                "settlement": settlement,
                "spot": spot,
                "considered": len(quotes),
                "ranked": ranked,
            },
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def crypto_iv_term_structure(currency: str, max_days: int = 120) -> str:
        """Near-ATM implied-vol term structure for a crypto (Deribit) — which expiry pays richest to write + the curve shape (backwardation/contango). Not advice."""
        cur = currency.upper()
        try:
            resolved = _spot_settlement(cur)
            if resolved is None:
                return _err(
                    "crypto_iv_term_structure",
                    f"Unsupported or unpriced '{currency}' ({'/'.join(deribit.supported_currencies())})",
                    filters,
                    disclaimer,
                )
            _, spot, settlement = resolved
            quotes = _call_chain(cur, spot, max_days, limit=60)
        except Exception:
            logger.exception("crypto_iv_term_structure failed for %s", cur)
            return _err(
                "crypto_iv_term_structure", "upstream options data unavailable", filters, disclaimer
            )
        result = iv_term_structure(spot=spot, quotes=quotes)
        return _ok(
            "crypto_iv_term_structure",
            {"currency": cur, "settlement": settlement, **asdict(result)},
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def crypto_regime_overwrite(
        currency: str,
        max_days: int = 60,
        base_target_delta: float = 0.25,
        defensiveness: float = 1.0,
        coins: float = 1.0,
    ) -> str:
        """Pick a covered-call strike tilted by the live macro regime — defensive (further OTM) in fragile regimes, richer premium in benign ones. defensiveness scales the tilt (0=neutral, 1=default, >1=amplified). Live spot + chain from Deribit. Not advice."""
        if regime_engine is None:
            return _err(
                "crypto_regime_overwrite", "regime engine not configured", filters, disclaimer
            )
        if not 0.0 < base_target_delta < 1.0:
            return _err(
                "crypto_regime_overwrite",
                "base_target_delta must be in (0, 1)",
                filters,
                disclaimer,
            )
        if defensiveness < 0.0:
            return _err(
                "crypto_regime_overwrite", "defensiveness must be >= 0", filters, disclaimer
            )
        cur = currency.upper()
        try:
            resolved = _spot_settlement(cur)
            if resolved is None:
                return _err(
                    "crypto_regime_overwrite",
                    f"Unsupported or unpriced '{currency}' ({'/'.join(deribit.supported_currencies())})",
                    filters,
                    disclaimer,
                )
            _, spot, settlement = resolved
            regime = to_generic_regime(regime_engine.classify().regime)
            quotes = _call_chain(cur, spot, max_days)
        except Exception:
            logger.exception("crypto_regime_overwrite failed for %s", cur)
            return _err(
                "crypto_regime_overwrite", "upstream options data unavailable", filters, disclaimer
            )
        result = regime_conditioned_overwrite(
            regime=regime,
            spot=spot,
            settlement=settlement,
            quotes=quotes,
            base_target_delta=base_target_delta,
            defensiveness=defensiveness,
            coins=coins,
        )
        return _ok(
            "crypto_regime_overwrite",
            {"currency": cur, "settlement": settlement, "spot": spot, **asdict(result)},
            filters,
            disclaimer,
        )

    def _f(value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("expected a number")
        return float(value)

    def _of(value: Any) -> float | None:
        return None if value is None else _f(value)

    def _i(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("expected a whole number")
        return value

    @mcp.tool(annotations=_RO_OPEN)
    def crypto_covered_call_ladder(
        currency: str, total_coins: float, legs: list[dict[str, Any]]
    ) -> str:
        """Calendar/strike covered-call ladder against a crypto treasury — coverage, blended yield, per-leg. legs: [{expiry_days, strike, coins, premium?, iv?, delta?}]. Live spot from Deribit. Not advice."""
        resolved = _spot_settlement(currency)
        if resolved is None:
            return _err(
                "crypto_covered_call_ladder",
                f"Unsupported or unpriced '{currency}'",
                filters,
                disclaimer,
            )
        cur, spot, settlement = resolved
        try:
            ladder_legs = [
                LadderLeg(
                    expiry_days=_i(leg["expiry_days"]),
                    strike=_f(leg["strike"]),
                    coins=_f(leg["coins"]),
                    premium=_of(leg.get("premium")),
                    iv=_of(leg.get("iv")),
                    delta=_of(leg.get("delta")),
                )
                for leg in legs
            ]
            result = covered_call_ladder(
                spot=spot, settlement=settlement, total_coins=_f(total_coins), legs=ladder_legs
            )
        except (KeyError, TypeError, ValueError) as exc:
            return _err(
                "crypto_covered_call_ladder", f"invalid ladder input: {exc}", filters, disclaimer
            )
        return _ok(
            "crypto_covered_call_ladder",
            {"currency": cur, "settlement": settlement, **asdict(result)},
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def crypto_option_roll(
        currency: str,
        coins: float,
        current_strike: float,
        current_expiry_days: int,
        current_entry_premium: float,
        current_close_premium: float,
        new_strike: float,
        new_expiry_days: int,
        new_open_premium: float,
        new_delta: float | None = None,
    ) -> str:
        """Roll a short call up/out: net credit, realized P&L on the closed leg, new cap/cushion. Premiums in native unit (coin/inverse, USD/linear). Live spot from Deribit. Not advice."""
        resolved = _spot_settlement(currency)
        if resolved is None:
            return _err(
                "crypto_option_roll", f"Unsupported or unpriced '{currency}'", filters, disclaimer
            )
        cur, spot, settlement = resolved
        try:
            result = roll_analysis(
                spot=spot,
                settlement=settlement,
                coins=coins,
                current_strike=current_strike,
                current_expiry_days=current_expiry_days,
                current_entry_premium=current_entry_premium,
                current_close_premium=current_close_premium,
                new_strike=new_strike,
                new_expiry_days=new_expiry_days,
                new_open_premium=new_open_premium,
                new_delta=new_delta,
            )
        except ValueError as exc:
            return _err("crypto_option_roll", f"invalid roll input: {exc}", filters, disclaimer)
        return _ok(
            "crypto_option_roll",
            {"currency": cur, "settlement": settlement, **asdict(result)},
            filters,
            disclaimer,
        )

    def _positions(raw: list[dict[str, Any]]) -> list[BookPosition]:
        out: list[BookPosition] = []
        for pos in raw:
            kind = pos.get("kind")
            side = pos.get("side")
            if kind not in ("call", "put") or side not in ("short", "long"):
                raise ValueError("each position needs kind call/put and side short/long")
            out.append(
                BookPosition(
                    kind=kind,
                    side=side,
                    strike=_f(pos["strike"]),
                    expiry_days=_i(pos["expiry_days"]),
                    coins=_f(pos["coins"]),
                    entry_premium=_f(pos["entry_premium"]),
                    iv=_of(pos.get("iv")),
                    mark_premium=_of(pos.get("mark_premium")),
                    label=pos.get("label") if isinstance(pos.get("label"), str) else None,
                )
            )
        return out

    @mcp.tool(annotations=_RO_OPEN)
    def crypto_options_book_mtm(
        currency: str, positions: list[dict[str, Any]], coins_held: float = 0.0
    ) -> str:
        """Mark a crypto options book + aggregate net Greeks (incl. underlying coin delta). positions: [{kind, side, strike, expiry_days, coins, entry_premium, iv?, mark_premium?}]. Live spot from Deribit. Not advice."""
        resolved = _spot_settlement(currency)
        if resolved is None:
            return _err(
                "crypto_options_book_mtm",
                f"Unsupported or unpriced '{currency}'",
                filters,
                disclaimer,
            )
        cur, spot, settlement = resolved
        try:
            result = book_mtm(
                spot=spot,
                settlement=settlement,
                positions=_positions(positions),
                coins_held=_f(coins_held),
            )
        except (KeyError, TypeError, ValueError) as exc:
            return _err(
                "crypto_options_book_mtm", f"invalid book input: {exc}", filters, disclaimer
            )
        return _ok(
            "crypto_options_book_mtm",
            {"currency": cur, "settlement": settlement, **asdict(result)},
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def crypto_options_scenario(
        currency: str,
        positions: list[dict[str, Any]],
        spot_shocks: list[float],
        iv_shocks: list[float] | None = None,
        coins_held: float = 0.0,
    ) -> str:
        """Spot×IV stress an options book + held coins → P&L grid with short-call assignment flags. spot_shocks fractional (e.g. [-0.3,0,0.3]); iv_shocks vol-point shifts. Live spot from Deribit. Not advice."""
        resolved = _spot_settlement(currency)
        if resolved is None:
            return _err(
                "crypto_options_scenario",
                f"Unsupported or unpriced '{currency}'",
                filters,
                disclaimer,
            )
        cur, spot, settlement = resolved
        try:
            result = scenario_stress(
                spot=spot,
                settlement=settlement,
                positions=_positions(positions),
                spot_shocks=[_f(s) for s in spot_shocks],
                iv_shocks=[_f(s) for s in iv_shocks] if iv_shocks else None,
                coins_held=_f(coins_held),
            )
        except (KeyError, TypeError, ValueError) as exc:
            return _err(
                "crypto_options_scenario", f"invalid scenario input: {exc}", filters, disclaimer
            )
        return _ok(
            "crypto_options_scenario",
            {"currency": cur, "settlement": settlement, **asdict(result)},
            filters,
            disclaimer,
        )


def _register_defi_tools(
    mcp: FastMCP, defillama: DefiLlamaClient, disclaimer: str, filters: list[ResponseFilter]
) -> None:
    @mcp.tool(annotations=_RO_OPEN)
    def defi_protocols(limit: int = 20) -> str:
        """Top DeFi protocols by Total Value Locked (DefiLlama)."""
        protocols = defillama.get_protocols(limit=limit)
        return _ok(
            "defi_protocols",
            {"count": len(protocols), "protocols": [asdict(p) for p in protocols]},
            filters,
            disclaimer,
        )

    @mcp.tool(annotations=_RO_OPEN)
    def defi_protocol(slug: str) -> str:
        """TVL detail for one DeFi protocol by DefiLlama slug (e.g. aave, lido)."""
        detail = defillama.get_protocol(slug)
        if detail is None:
            return _err("defi_protocol", f"No protocol '{slug}'", filters, disclaimer)
        return _ok("defi_protocol", detail, filters, disclaimer)

    @mcp.tool(annotations=_RO_OPEN)
    def defi_chains() -> str:
        """Aggregate DeFi TVL per blockchain (DefiLlama)."""
        return _ok("defi_chains", {"chains": defillama.get_chains()}, filters, disclaimer)


# ----------------------------------------------------------------------
# Internal helpers
# ----------------------------------------------------------------------


def _apply_filters(
    tool_name: str,
    response: dict[str, Any],
    filters: list[ResponseFilter],
    auth_context: dict[str, Any],
) -> dict[str, Any]:
    for f in filters:
        response = f(tool_name, response, auth_context=auth_context)
    return response


def _serialize_regime(result: RegimeResult, disclaimer: str) -> dict[str, Any]:
    out = result.to_dict()
    out["disclaimer"] = disclaimer
    return out


__all__ = ["ResponseFilter", "build_server"]
