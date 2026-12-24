# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Protocol Wealth, LLC and contributors.
"""MCP-over-HTTP sub-application for the FastAPI deployment.

Isolates the optional ``fastmcp`` dependency: importing this module is always
safe, but :func:`build_mcp_app` raises :class:`ImportError` if ``fastmcp`` is
not installed. The application factory treats that as "serve REST only".
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from typing import Any

from ..data.derivatives import DeribitClient, MboumOptionsClient
from ..data.onchain import DefiLlamaClient
from ..data.providers import MacroDataProvider, MarketDataProvider
from ..disclaimers import MC_DISCLAIMER, TERSE
from ..engine.accounting import PriceHistorian, build_default_historian
from ..engine.regime import RegimeEngine
from ..mcp.server import build_server
from .accounting.contract import (
    ACCOUNTING_CONTRACT_VERSION,
    AccountingInputError,
)
from .accounting.contract import (
    find_identity_keys as find_accounting_identity_keys,
)
from .accounting.tools import build_tool_handlers as build_accounting_tool_handlers
from .planning.contract import (
    CONTRACT_VERSION as PLANNING_CONTRACT_VERSION,
)
from .planning.contract import (
    PlanningInfeasibleError,
    PlanningInputError,
)
from .planning.contract import (
    find_identity_keys as find_planning_identity_keys,
)
from .planning.tools import build_tool_handlers as build_planning_tool_handlers
from .scoring import build_scoring_context, build_scoring_framework

#: One-line native-MCP descriptions for the planning tools. The full request
#: shapes live in the planning wire contract; the tool takes the request as a
#: JSON object in ``body``.
_PLANNING_TOOL_DESCRIPTIONS = {
    "monte_carlo_decumulation": (
        "Monte Carlo retirement decumulation simulation across return models "
        "(incl. live-regime-aware), with optional spendSchedule shocks, optional "
        "first-class `ltcShock` healthcare-cost stress and same-seed with/without "
        "shock impact (not combined with `guardrails` in this version), optional "
        "de-identified goals funded path-by-path in priority order, "
        "optional Guyton-Klinger dynamic-withdrawal guardrails (pass `guardrails`), "
        "and report diagnostics including Wilson success intervals, depletion "
        "curves, shortfall, and first-decade deciles. Pass the planning request as "
        "a JSON object in `body`."
    ),
    "solve_goal": (
        "Multi-variable goal solver: back into the value of ONE plan variable that "
        "hits a target retirement success probability, over the in-process Monte "
        "Carlo decumulation engine. Pass `solveFor` (one of annual_spend, "
        "annual_contribution, savings_rate, retirement_age, initial_savings), "
        "`targetSuccess` (0-1), optional `bounds` {min,max}, and the rest of a full "
        "monte_carlo_decumulation body (savings_rate also needs `annualIncome`; "
        "optional de-identified `goals` are honored in every solver iteration). "
        "Returns the solved value, whether it's feasible (with `bestAchievable` when "
        "the target is above the in-bounds ceiling — never errors), the confirmed "
        "success at a full-paths run, and a monotone success curve. Pinned seed + "
        "reduced-path search. Identity-free (numbers + enums). Illustration only, "
        "not advice. JSON request object in `body`."
    ),
    "risk_based_guardrails": (
        "Probability-of-success spending guardrails for one plan, over the same "
        "in-process Monte Carlo decumulation engine and pinned seed as solve_goal. "
        "Pass optional `preset` ('classic' default or 'fitzpatrick_tharp' with "
        "1.00/0.80/0.25 thresholds, asymmetric 0.80/0.45 resets, and 5% anti-whipsaw "
        "filter), optional `spendingCurve` ('flat' default or 'blanchett_smile'), "
        "optional `thresholds` {upper, target, lower} (defaults 0.90/0.80/0.70 classic), "
        "and the rest of a full monte_carlo_decumulation body (static spending; omit "
        "Guyton-Klinger `guardrails`). Returns today's success, zone, client-safe "
        "`status` ('on_track' | 'raise_available' | 'review_recommended'), trigger "
        "portfolio values, reset targets, anti-whipsaw outcome, spending curve preview, "
        "and pinned determinism metadata. Identity-free (numbers + enums). Advisor "
        "analysis, not advice. JSON request object in `body`."
    ),
    "analyze_goals": (
        "Goal-based funding analysis: for each financial goal (education, home, "
        "legacy, major purchase) the inflation-grown future cost, the projected "
        "resources (earmarked assets grown + the future value of monthly "
        "contributions), the funded ratio/percent and status, the shortfall "
        "(future + present value), and the level monthly contribution that would "
        "fully fund it — plus a present-value-weighted overall funded percentage. "
        "Pass `goals` (each `{id, kind?, targetAmount, yearsToGoal, currentAssets?, "
        "monthlyContribution?, priority?, fundingYears?, inflationRate?, expectedReturn?}`) + "
        "optional `defaultInflationRate` / `defaultExpectedReturn` and optional "
        "`sharedFundingPool` for priority-ordered shared-resource allocation. "
        "Identity-free (no labels). Illustration only, not advice. JSON request object in `body`."
    ),
    "project_cash_flow": (
        "Deterministic year-by-year cash-flow + net-worth projection: from today "
        "through a terminal age, grow earned income by a wage COLA and spending by "
        "inflation, take federal ordinary tax, save surplus into the portfolio "
        "(compounding at the expected return) or fund a deficit by a tax-grossed-up "
        "withdrawal, and track the net-worth (portfolio − liabilities) line — plus "
        "lifetime income / expense / tax totals, the effective tax rate, peak net "
        "worth, and the age the portfolio is exhausted, if ever. The deterministic "
        "companion to the Monte-Carlo fan chart. Pass `currentAge`, `retirementAge`, "
        "`terminalAge`, `currentIncome`, `currentExpenses`, and either "
        "`currentPortfolio` or S8 `accountBalances` + optional `filingStatus`, "
        "`incomeGrowthRate`, `expenseInflationRate`, "
        "`healthcareInflationRate`, optional `ltcShock`, `expectedReturn`, "
        "`retirementIncome`, `incomeStreams` (age-bounded pension/annuity payments), `currentLiabilities`, `baseYear`. "
        "For S8 waterfall mode, optionally pass `accountBalances` split across "
        "taxable/traditional/roth, optional `accountReturns`, and optional early "
        "withdrawal penalty settings; existing single-bucket callers are unchanged. "
        "Pass `birthYear` (a birth YEAR, never a date) together with "
        "`accountBalances` to force and tax each year's required minimum "
        "distribution from the traditional bucket (SECURE 2.0 start age; must agree "
        "with `currentAge` in `baseYear` within one year). Without `birthYear` no "
        "RMDs are modeled. "
        "Identity-free (numbers, filing status and birth year only). Illustration only, not "
        "advice. JSON request object in `body`."
    ),
    "cashflow_planning_bridge": (
        "Public-safe bridge from private monthly-close aggregates into planning "
        "assumptions: annualized spend/income/savings, normalized annual spend "
        "after one-time adjustment, cash-reserve target/gap, retirement income "
        "floor, lifestyle spending band, warnings, and recommended next tools. "
        "Consumes derived numbers only — no raw transactions, merchant/payee text, "
        "account nicknames, household records, notes, approvals, or audit state. "
        "JSON request object in `body`."
    ),
    "cash_reserve_analysis": (
        "Cash-reserve coverage against essential spending and optional total-spend "
        "secondary target: target reserve, gaps, months covered, and reserve status. "
        "Consumes aggregate spending/reserve numbers only. JSON request object in `body`."
    ),
    "budget_pacing_projection": (
        "Month-end budget pacing from month-to-date aggregate spending, monthly "
        "budget, and known future remaining items not already included in MTD "
        "spend. Returns projected month-end spend, variance, pacing status, "
        "warning level, and assumptions. JSON request object in `body`."
    ),
    "education_funding": (
        "Education funding: inflate annual education costs, project current "
        "savings plus monthly contributions, and solve monthly/annual/lump-sum "
        "needs for one or more de-identified students. JSON request object in "
        "`body`."
    ),
    "education_vehicle_rules": (
        "Education vehicle rules: reference 529 / Coverdell ESA / UGMA-UTMA "
        "comparison table for a tax year, including gift-exclusion and "
        "Coverdell phaseout fields. JSON request object in `body`."
    ),
    "income_layering": (
        "Income layering: deterministic per-year stacked income timeline filling "
        "a spending target with earned income, Social Security, pension/annuity "
        "streams, forced RMDs, and tax-aware portfolio withdrawals. Optional "
        "bracket-fill shows additional traditional withdrawals up to a target "
        "federal marginal rate; optional state/residency fields add illustrative "
        "state-tax layers; optional spouse/survivor fields model household Social "
        "Security and filing-status transitions. De-identified numeric inputs only. "
        "JSON request object in `body`."
    ),
    "glide_path": "Equity-weight glide path by age across the horizon. JSON request object in `body`.",
    "tax_aware_withdrawal": (
        "RMD-first, tax-efficient withdrawal sequencing with optional birthYear "
        "RMD start-age policy and optional state/residency tax layer. JSON request "
        "object in `body`."
    ),
    "correlation_matrix": (
        "Real-data return correlation across asset classes (Ledoit-Wolf shrinkage). "
        "JSON request object in `body`."
    ),
    "capital_market_assumptions": (
        "Forward return/volatility/correlation assumptions per asset class. "
        "JSON request object in `body`."
    ),
    "historical_blend": (
        "Historical index-blend exhibit: calendar-year returns, trailing "
        "annualized windows, growth-of-dollar series, and annualized mean / "
        "sigma bands from public asset-class proxy histories. JSON request "
        "object in `body`."
    ),
    "regime_return_generator": (
        "Live macro regime + transition matrix + path cache key for regime-aware "
        "return generation. JSON request object in `body`."
    ),
    "roth_conversion": (
        "Roth conversion calculator: convert-now vs. leave-pre-tax after-tax "
        "comparison with the true incremental (bracket-creep) federal tax and a "
        "breakeven retirement rate. JSON request object in `body`."
    ),
    "sequence_of_returns_stress": (
        "Sequence-of-returns stress: replay one return set worst-first / "
        "best-first / as-given to isolate the ordering effect on a withdrawal "
        "plan. JSON request object in `body`."
    ),
    "rmd": (
        "Required Minimum Distribution: IRS Uniform Lifetime Table RMD for a "
        "traditional account given age (the owner's age at year end, 0-120; "
        "never a birth year) + prior-year-end balance, with optional birthYear "
        "start-age policy. JSON request object in `body`."
    ),
    "tax_bracket_headroom": (
        "Tax-bracket headroom / Roth-fill: marginal bracket + ordinary-income "
        "room before the next federal rate (or up to a target rate). JSON request "
        "object in `body`."
    ),
    "inherited_ira_analysis": (
        "Inherited IRA 10-year strategy comparison: lump-sum, equal annual, and "
        "bracket-smoothed beneficiary distributions with incremental federal "
        "ordinary-tax estimates and eligible-designated-beneficiary carve-out "
        "notes. Strategy comparison only; not a separate annual RMD compliance "
        "calculator. De-identified numeric inputs only. JSON request object in `body`."
    ),
    "household_social_security_benefits": (
        "Two-worker Social Security illustration with both survivor cases. In body, send "
        "primaryPiaMonthly, spousePiaMonthly, primaryClaimAge, spouseClaimAge, "
        "primaryFraAge and spouseFraAge as numbers only. Whole claim ages 62-70 and FRA ages "
        "63-70. Assumes same-age workers, both filed, survivor at full retirement age. "
        "Omits earnings test, deemed filing and GPO/WEP."
    ),
    "social_security_claiming": (
        "Social Security claiming-age: benefit at each claim age 62-70 from the "
        "PIA + breakeven ages between strategies. JSON request object in `body`."
    ),
    "regime_conditioned_swr": (
        "Regime-conditioned safe withdrawal rate: a base SWR adjusted for the "
        "LIVE macro regime (illustrative overlay). JSON request object in `body`."
    ),
    "portfolio_xray": (
        "Portfolio X-ray: regime-aware structural diagnostics (concentration, "
        "diversification, tax-location mix, and EMF regime sensitivity vs the live "
        "regime) for a de-identified portfolio. JSON request object in `body`."
    ),
    "optimize_allocation": (
        "Optimizer-driven target asset-class weights: composes the engine's "
        "capital-market assumptions (forward house-view returns or a `historical` "
        "mean, real-data volatility, Ledoit-Wolf-shrunk correlations) into a "
        "mean-variance optimization. Drive it with a `riskProfile` "
        "(conservative..aggressive), an explicit `objective` (max_sharpe / "
        "min_volatility / max_quadratic_utility / efficient_return / "
        "efficient_risk), or — by default — an objective selected for the LIVE "
        "macro regime. Optional `assetClassIds`, `weightBounds`, `riskFreeRate`. "
        "Illustration only, not advice. JSON request object in `body`."
    ),
    "risk_profile_score": (
        "Score a fixed, PII-free risk questionnaire into the optimizer-compatible "
        "`riskProfile` enum, annual volatility band, and suggested asset-class "
        "weights. Illustration only, not advice. Advisor override/audit workflow "
        "stays private. JSON request object in `body`."
    ),
    "build_planning_report": (
        "Assemble the de-identified outputs of the other planning tools into one "
        "ordered, render-ready report envelope: canonical section order, "
        "auto-derived findings for recognized section kinds, consolidated "
        "assumptions, and the comprehensive disclaimer. Pass `sections` (each "
        "`{kind, title?, data?, findings?, assumptions?}`) + optional `title` / "
        "`includeRegime`; pass `preset: 'wealth_roadmap'` plus `scope` for the "
        "PW Wealth Roadmap preset with required scope disclosures, replay "
        "metadata, and priority-action release guard. PII-free; not an IPS. "
        "JSON request object in `body`."
    ),
    "fire": (
        "FIRE / Coast-FIRE: the FIRE number (spend ÷ safe withdrawal rate), the "
        "coast number needed today, and years/age to financial independence with "
        "level contributions. JSON request object in `body`."
    ),
    "risk_metrics": (
        "Return-series risk metrics: annualized return/volatility, Sharpe, Sortino, "
        "max drawdown, and historical VaR/CVaR for a supplied periodic return "
        "series. JSON request object in `body`."
    ),
    "performance_analysis": (
        "Composite public-safe performance math: time-weighted return, "
        "money-weighted return/XIRR, fee drag, and benchmark-relative return "
        "deltas from de-identified numeric series. Illustration only, not advice. "
        "JSON request object in `body`."
    ),
    "rebalance": (
        "Rebalance-to-target: per-asset drift from target weights and the "
        "self-financing trade list (with one-way turnover) for the blended "
        "portfolio. JSON request object in `body`."
    ),
    "tax_location_scorecard": (
        "Dammon-Spatt-Zhang (2004) tax-location scorecard: flags tax-inefficient "
        "yield in taxable accounts and high-growth equity in traditional accounts, "
        "keeping unknown buckets and unclassified assets explicit. JSON request "
        "object in `body`."
    ),
    "tax_aware_trim_preview": (
        "Read-only trim proposal, IRA/Roth lots first, then taxable lots by lowest "
        "estimated tax per dollar raised (executes no orders): "
        "flags 30-day wash-sale windows (IRC §1091) and marks missing taxable "
        "cost basis explicitly without assuming $0. JSON request object in `body`."
    ),
    "irmaa_headroom": (
        "IRMAA headroom: room before the next *projected* Medicare Part B+D "
        "income-surcharge cliff in a target premium year (the 2-year MAGI "
        "lookback), with a safety buffer below the projected floor. Pass "
        "target_premium_year, magi_ex_conversion, per_person, inflation, buffer, "
        "and either irmaa_table or filing_status. JSON request object in `body`."
    ),
    "analyze_roth_conversion": (
        "Composite multi-year Roth-conversion analysis: sizes the conversion under "
        "BOTH the tax-bracket ceiling and the projected-IRMAA ceiling (IRMAA "
        "usually binds for a 60-something retiree), with pro-rata basis, the "
        "Social-Security torpedo, LTCG stacking, NIIT, state treatment, the "
        "liquidity gate, and the do-nothing RMD drag. Pass a PII-free "
        "PlanningContract under `contract` (+ optional injected tables). JSON "
        "request object in `body`."
    ),
    "sequence_conversions": (
        "Multi-year Roth-conversion sequencer: the per-year split + totals across "
        "the intent years against both ceilings (the roll-up only; "
        "analyze_roth_conversion returns the same split with full detail). Pass a "
        "PlanningContract under `contract`. JSON request object in `body`."
    ),
}

#: Native-MCP descriptions for the four public accounting handlers. Accounting's
#: internal ``describe`` handler is intentionally omitted: the MCP server already
#: owns the top-level ``describe`` name and reports this category there.
_ACCOUNTING_TOOL_DESCRIPTIONS = {
    "price_history": (
        "Resolve historical USD prices through the configured oracle chain plus "
        "caller-supplied overrides. Uncovered observations remain explicit null "
        "gaps. Pass a de-identified accounting request object in `body`."
    ),
    "decode_onchain_events": (
        "Normalize de-identified public-chain transaction movements into the "
        "versioned onchain accounting event ledger. Pass the request object in "
        "`body`; opaque account and transaction references only."
    ),
    "compute_cost_basis": (
        "Compute account-scoped FIFO lots, dispositions, transfer and fee treatment, "
        "closing valuation, lineage, and structured completeness over a de-identified "
        "event ledger. Pass the request object in `body`."
    ),
    "onchain_pnl_report": (
        "Aggregate realized onchain dispositions by year and holding term over the "
        "account-scoped FIFO engine. Tax-awareness recordkeeping only, not tax advice "
        "or a tax return. Pass the de-identified request object in `body`."
    ),
}


def _build_planning_mcp_tools(
    market: MarketDataProvider, regime_engine: RegimeEngine
) -> list[tuple[str, str, Callable[[dict[str, Any]], str]]]:
    """Adapt the planning gateway handlers into native-MCP tool callables.

    Reuses :func:`build_tool_handlers` verbatim (zero logic duplication) and
    mirrors the REST gateway's contract: a fail-closed PII scan, ``contractVersion``
    echo, and human-readable validation errors surfaced as ``ToolError`` (the
    canonical MCP error channel). Returned as ``(name, description, fn)`` triples
    for :func:`build_server`'s generic ``extra_tools`` registration.
    """
    from fastmcp.exceptions import ToolError

    handlers = build_planning_tool_handlers(market=market, regime_engine=regime_engine)
    specs: list[tuple[str, str, Callable[[dict[str, Any]], str]]] = []

    def _adapt(
        handler: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> Callable[[dict[str, Any]], str]:
        def _run(body: dict[str, Any]) -> str:
            if not isinstance(body, dict):
                raise ToolError("request body must be a JSON object")
            offenders = find_planning_identity_keys(body)
            if offenders:
                raise ToolError(
                    "identity fields are not accepted by this PII-free engine: "
                    f"{', '.join(sorted(set(offenders)))}. "
                    "Planning uses age, not date of birth."
                )
            try:
                payload = handler(body)
            except (PlanningInputError, PlanningInfeasibleError) as exc:
                raise ToolError(str(exc)) from exc
            payload.setdefault("contractVersion", PLANNING_CONTRACT_VERSION)
            payload.setdefault("disclaimer", MC_DISCLAIMER)
            return json.dumps(payload, indent=2)

        return _run

    for tool_id, handler in handlers.items():
        specs.append((tool_id, _PLANNING_TOOL_DESCRIPTIONS[tool_id], _adapt(handler)))
    return specs


def _build_accounting_mcp_tools(
    price_historian: PriceHistorian,
) -> list[tuple[str, str, Callable[[dict[str, Any]], str]]]:
    """Adapt the REST accounting handlers into native-MCP full-profile tools."""
    from fastmcp.exceptions import ToolError

    handlers = build_accounting_tool_handlers(price_historian=price_historian)
    specs: list[tuple[str, str, Callable[[dict[str, Any]], str]]] = []

    def _adapt(
        handler: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> Callable[[dict[str, Any]], str]:
        def _run(body: dict[str, Any]) -> str:
            if not isinstance(body, dict):
                raise ToolError("request body must be a JSON object")
            offenders = find_accounting_identity_keys(body)
            if offenders:
                raise ToolError(
                    "identity fields are not accepted by this PII-free engine: "
                    f"{', '.join(sorted(set(offenders)))}. "
                    "Accounting uses opaque references and public onchain facts; remove any "
                    "name/contact/id/wallet-address fields."
                )
            try:
                payload = handler(body)
            except AccountingInputError as exc:
                raise ToolError(exc.public_message) from exc
            payload.setdefault("contractVersion", ACCOUNTING_CONTRACT_VERSION)
            payload.setdefault("disclaimer", TERSE)
            return json.dumps(payload, indent=2)

        return _run

    for tool_id, description in _ACCOUNTING_TOOL_DESCRIPTIONS.items():
        specs.append((tool_id, description, _adapt(handlers[tool_id])))
    return specs


def build_configured_server(
    regime_engine: RegimeEngine,
    market: MarketDataProvider,
    macro: MacroDataProvider,
    *,
    price_historian: PriceHistorian | None = None,
) -> Any:
    """Build the configured nexus-core MCP server (shared by HTTP + stdio).

    By default wires the full educational tool set — regime (current_regime, regime_signals),
    the EMF ``score_asset`` (sharing the REST ``/api/score`` context builder +
    framework, so MCP and REST return identical scores), market quotes/history,
    FRED economic series, DefiLlama TVL, the options pricing/overlay + Deribit
    crypto-option tools, and the planning tools (monte_carlo_decumulation,
    solve_goal, risk_based_guardrails, analyze_goals, project_cash_flow, cashflow_planning_bridge,
    cash_reserve_analysis, budget_pacing_projection, education_funding,
    education_vehicle_rules, income_layering, glide_path, tax_aware_withdrawal,
    correlation_matrix,
    historical_blend,
    regime_return_generator,
    capital_market_assumptions, roth_conversion, sequence_of_returns_stress, rmd,
    tax_bracket_headroom, inherited_ira_analysis, social_security_claiming, household_social_security_benefits, regime_conditioned_swr,
    portfolio_xray, optimize_allocation, risk_profile_score, fire, risk_metrics,
    performance_analysis, rebalance, the
    composite Roth/IRMAA trio analyze_roth_conversion, sequence_conversions,
    irmaa_headroom, plus build_planning_report), and the four accounting
    calculation tools (price_history, decode_onchain_events, compute_cost_basis,
    onchain_pnl_report). Planning and accounting both reuse their REST handler
    registries. When ``NEXUS_PUBLIC_MCP_PROFILE=demo``, the native MCP transport
    registers only closed-world demo tools that do not call live vendors;
    production REST/JSON callers should use the gated HTTP routes.

    Both transports build from here so the stdio server (``nexus-core mcp``,
    for Claude Desktop) and the HTTP server (``/mcp``) expose an identical set
    of tools.

    Args:
        regime_engine: Configured regime engine.
        market: Market data provider (scoring context + market/options tools).
        macro: Macro data provider (FRED economic-series tool).
        price_historian: Accounting price resolver. The HTTP app injects the
            same instance used by its restricted REST accounting gateway.

    Raises:
        ImportError: If ``fastmcp`` is not installed (``build_server`` guards).
    """
    profile = os.environ.get("NEXUS_PUBLIC_MCP_PROFILE", "full").strip().lower() or "full"
    if profile == "demo":
        return build_server(name="nexus-core", disclaimer=TERSE, tool_profile="demo")

    historian = price_historian or build_default_historian()
    planning_tools = _build_planning_mcp_tools(market, regime_engine)
    accounting_tools = _build_accounting_mcp_tools(historian)

    return build_server(
        name="nexus-core",
        regime_engine=regime_engine,
        scoring_framework=build_scoring_framework(),
        score_context_factory=lambda ticker: build_scoring_context(
            ticker, market=market, regime_engine=regime_engine
        ),
        market=market,
        macro=macro,
        deribit=DeribitClient(),
        mboum_options=MboumOptionsClient(),
        defillama=DefiLlamaClient(),
        disclaimer=TERSE,
        extra_tools=[*planning_tools, *accounting_tools],
        extra_tool_categories={
            "planning": [name for name, _description, _fn in planning_tools],
            "accounting": [name for name, _description, _fn in accounting_tools],
        },
        contract_versions={"accounting": ACCOUNTING_CONTRACT_VERSION},
        tool_profile="full",
    )


def build_mcp_app(
    regime_engine: RegimeEngine,
    market: MarketDataProvider,
    macro: MacroDataProvider,
    *,
    price_historian: PriceHistorian | None = None,
) -> Any:
    """Return a Starlette ASGI app exposing the nexus-core MCP server over HTTP.

    The returned app carries a ``.lifespan`` the parent FastAPI app must adopt
    for the MCP session manager to initialise. See :func:`build_configured_server`
    for the tool set.

    Raises:
        ImportError: If ``fastmcp`` is not installed (``build_server`` guards).
    """
    return build_configured_server(
        regime_engine,
        market,
        macro,
        price_historian=price_historian,
    ).http_app(path="/")


__all__ = ["build_configured_server", "build_mcp_app"]
