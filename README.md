# Nexus Core

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)

Nexus Core is an open-source Python library and self-hostable web service for
financial calculations: a macro regime classifier, an eight-check company
scoring method, option pricing, liquidity-pool math, retirement-planning math,
and cost-basis accounting for digital assets. It serves them as a REST API and
as Model Context Protocol (MCP) tools, the standard that lets AI assistants
call outside tools.

It is for developers and advisers who want to read, run, or adapt the
calculations.

Protocol Wealth LLC, an SEC-registered investment adviser (CRD #335298),
publishes it and runs its own private deployment. There is no public hosted
endpoint to rely on: to use Nexus Core, install it and run it yourself.

It is not a product, and it is not investment, tax, or legal advice. It places
no trades, is built to take de-identified inputs only, and is provided as-is
under Apache-2.0 with no support commitment.

Patent pending (provisional applications filed). See [PATENTS](PATENTS).

## Status

Under active development. Interfaces can change between releases; [CHANGELOG.md](CHANGELOG.md) records each change.

What is tested: the calculation engines, the REST routes and the MCP tools are
covered by the test suite in [`tests/`](tests). CI runs lint, a strict type
check and the suite with an 80% line-coverage floor on every pull request. To
run the same checks:

```bash
pip install -e ".[dev,serve]"
ruff check src/ tests/
ruff format --check src/ tests/
mypy --strict src/nexus_core/
pytest -q --cov=src/nexus_core --cov-fail-under=80
```

What is not provided: user accounts, client records, an audit trail, or a
review workflow. If you run this with real data you are responsible for your
own access control, input validation, data handling and retention.

## Install

The PyPI distribution is `pw-nexus-core`. The bare `nexus-core` name on PyPI is
an unrelated project that Protocol Wealth does not maintain.

```bash
pip install "pw-nexus-core[serve]"     # the HTTP API and MCP-over-HTTP server
pip install "pw-nexus-core[mcp]"       # the local stdio MCP server
pip install pw-nexus-core              # core only: regime and scoring
```

Other extras: `optimization` (PyPortfolioOpt, Riskfolio-Lib, skfolio),
`pricing` (QuantLib), `edgar` (edgartools, Arelle, sec-parser,
sec-edgar-downloader), `market` (yfinance), `ai` (FinRL, transformers, torch;
heavy), `onchain` (web3), `planning` (adds nothing beyond core), `dev`, and
`all`.
[`pyproject.toml`](pyproject.toml) is the source of truth. Some extras install
libraries that no module imports yet; [docs/attribution.md](docs/attribution.md)
says which.

PyPI 1.0.3 is the 2026-10-29 release. Changes listed under Unreleased in
[CHANGELOG.md](CHANGELOG.md) are on `main` only; to install them:

```bash
pip install "pw-nexus-core[serve] @ git+https://github.com/Protocol-Wealth/nexus-core.git@main"
```

To install a tagged release from source:

```bash
pip install "pw-nexus-core[serve] @ git+https://github.com/Protocol-Wealth/nexus-core.git@v1.0.3"
```

## Quick start

Run the service and call it:

```bash
pip install "pw-nexus-core[serve]"
nexus-core serve     # HTTP API and MCP-over-HTTP on port 8080 (binds 0.0.0.0; set HOST to change)

curl http://127.0.0.1:8080/health
curl http://127.0.0.1:8080/api/regime              # current macro regime
curl http://127.0.0.1:8080/api/planning/tools      # planning contract and tool ids

# a planning tool (educational, PII-free: send age, never date of birth)
curl -X POST http://127.0.0.1:8080/api/planning/tools/glide_path \
  -H 'Content-Type: application/json' \
  -d '{"currentAge": 40, "retirementAge": 65, "horizonAge": 95,
       "startEquityWeight": 0.8, "endEquityWeight": 0.4, "shape": "linear"}'
```

Interactive API docs are at `/docs`, and a setup guide for MCP clients is at
`/mcp-guide`, both on the server you run.

The other two commands:

```bash
nexus-core mcp       # MCP server over stdio, for a local MCP client
nexus-core snapshot  # write one daily benchmark and regime snapshot (needs DATABASE_URL)
```

In Python, the regime engine is built over data providers:

```python
from nexus_core.app.main import build_market_provider
from nexus_core.data.macro import FredMacroData
from nexus_core.engine.regime import RegimeEngine

engine = RegimeEngine(market_data=build_market_provider(), macro_data=FredMacroData())
result = engine.classify()
print(result.to_dict())  # regime code, confidence, per-signal breakdown, rationale
```

See [`examples/`](examples) for more runnable examples.

### Connecting an MCP client

Any MCP client can connect to a server you run. For a client that reads a
`.mcp.json` file:

```json
{
  "mcpServers": {
    "nexus-core": {
      "type": "http",
      "url": "http://127.0.0.1:8080/mcp/"
    }
  }
}
```

## What it accepts

Every route and tool is read-only. The planning and accounting gateways are
built for de-identified inputs: ages instead of dates of birth, opaque account
and transaction references, aggregated balances. The planning gateway rejects a
fixed list of identity field names (`IDENTITY_KEYS` in
`src/nexus_core/app/planning/contract.py`); it does not inspect values, so
keeping identifying data out of the values is the caller's job.

Each external data integration degrades to `None`, an empty result, or `503`
when its provider key is absent.

## API


| Endpoint | Description |
|----------|-------------|
| `GET /` | Landing page |
| `GET /health` | Liveness probe (exempt from the rate limit) |
| `GET /health/db` | Database connectivity probe (rate-limited) |
| `GET /docs` | Interactive OpenAPI / Swagger UI |
| `GET /mcp-guide` · `GET /llms.txt` | MCP client setup guide · agent site map (llmstxt.org) |
| `GET /.well-known/security.txt` | RFC 9116 disclosure pointer |
| `GET /api/usage` | Provider usage / quota report |
| `POST /mcp` | Model Context Protocol over HTTP (FastMCP; also available over stdio). The `full` profile registers the research tools, `health` / `describe` / `get_quotes`, the planning tools and four accounting tools; the `demo` profile registers only closed-world calculation tools. Call `tools/list` for the current set. All tools are read-only |
| `GET /api/planning/tools` · `POST /api/planning/tools/{id}` | Planning JSON gateway (PII-free). `GET` returns the contract version and the current tool list; the registry is `src/nexus_core/app/planning/tools.py`. Legacy `/mcp/tools` aliases remain for compatibility |
| `GET /api/accounting/tools` · `POST /api/accounting/tools/{id}` | REST accounting gateway: `describe`, `price_history`, `decode_onchain_events`, `compute_cost_basis` and `onchain_pnl_report`. `GET` returns the contract version. The four calculation handlers are also registered as MCP tools in the `full` profile |


| Endpoint | Description |
|----------|-------------|
| `GET /api/regime` | Macro regime classification |
| `GET /api/regime/signals` | Raw regime signal readings |
| `GET /api/regime/history` | Stored daily regime classifications (`503` without `DATABASE_URL`) |
| `GET /api/score/{ticker}` | Eight-check durability score (SEC EDGAR fundamentals) |
| `GET /api/layer/{ticker}` | Durability-layer classification (L1..L7) + display name, horizon, λ ceiling, per-regime weights, and the rule that decided it |
| `GET /api/layers` | The published 7-layer durability stack (names, horizons, λ ceilings, regime weights) |

### Market & Economic Data

| Endpoint | Description |
|----------|-------------|
| `GET /api/market/quote/{symbol}` | Latest quote (yfinance/MBOUM/MarketStack/CoinGecko composite) |
| `GET /api/market/history/{symbol}` | OHLCV price history |
| `GET /api/economic/{series_id}` | FRED economic series |

### Options (educational)

| Endpoint | Description |
|----------|-------------|
| `GET /api/options/price` | Black-Scholes price + Greeks |
| `GET /api/options/overlay/covered-call` | Covered-call overlay illustration |
| `GET /api/options/overlay/cash-secured-put` | Cash-secured-put overlay illustration |
| `GET /api/options/overlay/collar` | Protective-collar overlay illustration |
| `POST /api/options/overlay/collar-screen` | Batch equity collar screen (≤25 positions; dividend-aware theoretical pricing) |
| `POST /api/options/overlay/collar-book` | Multi-name collar book assembly (≤50 pre-screened candidates; whole-contract sizing, position/sector caps; optional executable-fill haircut from bid-side call / ask-side put) — advisor research worksheet, no orders |
| `GET /api/options/equity/{symbol}/expirations` | Listed equity option expirations by bucket (weekly/monthly; MBOUM-backed, 503 without key) |
| `GET /api/options/equity/{symbol}/chain?expiration=` | Normalized single-expiration equity option chain — bid/ask, OI, IV, delta (expiration required) |
| `GET /api/options/crypto/currencies` | Crypto option underliers + settlement model (Deribit) |
| `GET /api/options/crypto/{currency}/instruments` | Deribit crypto options — BTC/ETH (inverse) + SOL/XRP/TRX/AVAX (USDC-linear) |
| `GET /api/options/crypto/instrument/{instrument_name}` | Deribit crypto option detail |
| `GET /api/options/crypto/{currency}/protective-put` | Settlement-aware protective-put floor (cost of protection) |
| `GET /api/options/crypto/{currency}/collar` | Settlement-aware protective collar (put floor + financing call) |
| `GET /api/options/crypto/{currency}/covered-call` | Settlement-aware covered-call overwrite illustration (coin yield) |
| `GET /api/options/crypto/{currency}/covered-call-chain` | Rank live OTM calls by annualized covered-call yield |
| `GET /api/options/crypto/{currency}/regime-overwrite` | Covered-call strike tilted by the current macro regime |
| `GET /api/options/crypto/{currency}/iv-term-structure` | Near-ATM implied-vol curve across tenors (which expiry pays richest) |
| `GET /api/options/crypto/{currency}/vol-skew` | Call-side IV + vega by strike (which strike is richest to write) |
| `POST /api/options/crypto/{currency}/ladder` | Calendar/strike covered-call ladder (coverage, blended yield) |
| `POST /api/options/crypto/{currency}/roll` | Roll a short call (up/out net-credit economics) |
| `POST /api/options/crypto/{currency}/book/mtm` | Mark an options book + aggregate Greeks |
| `POST /api/options/crypto/{currency}/book/scenario` | Spot×IV stress grid + assignment flags |

### On-Chain & DeFi

| Endpoint | Description |
|----------|-------------|
| `GET /api/wallet/{address}` | Anonymous EVM wallet balance (DeBank) |
| `GET /api/chain/chains` | Supported chains |
| `GET /api/chain/balance/{chain}/{address}` | Multi-chain native balance (Tatum) |
| `GET /api/chain/native/{address}` | Native balance lookup |
| `GET /api/vaults` | DeFi vault discovery (vaults.fyi v2) |
| `GET /api/vaults/chains` | Vault-supported chains |
| `GET /api/solana/price/{mint}` | Solana SPL token USD price (Jupiter, keyless) |
| `GET /api/solana/prices?mints=` | Batch Solana SPL token USD prices (Jupiter, keyless) |
| `GET /api/accounting/tools` | Accounting contract/tool discovery for de-identified onchain analysis |
| `POST /api/accounting/tools/{tool_id}` | Historical pricing, event decoding, FIFO cost basis, and realized-PnL calculations over opaque references |

### LP Analytics (Uniswap V3 + Aerodrome Slipstream)

| Endpoint | Description |
|----------|-------------|
| `GET /api/lp/chains` | Chains/versions with LP analytics |
| `GET /api/lp/uniswap-v3/{chain}/positions?owner=` | Open Uniswap V3 positions owned by a public EVM address (token units, no USD valuation) |
| `GET /api/lp/uniswap-v3/{chain}/{token_id}/analytics` | Position value, in-range status, exact impermanent-loss-vs-HODL, fee-APR estimate, uncollected fees, Merkl reward APR → total APR (USD prices required as query params) |
| `GET /api/lp/uniswap-v3/{chain}/{token_id}/vs-benchmark` | Position return vs. hold-strategy benchmark returns over a window (USD prices required as query params) |
| `GET /api/lp/aerodrome/{token_id}/analytics` | Aerodrome Slipstream position on **Base**, read on-chain (RPC) — value, in-range, token amounts, uncollected fees (USD prices required as query params). IL, fee APR, and AERO gauge APR are not available in on-chain-only mode (reported null/zero) |

Supported chains (Uniswap V3): **ethereum, base, optimism, polygon**. (Arbitrum's published subgraph uses an incompatible schema and is not supported.) Aerodrome Slipstream — a Uniswap-V3 CLMM sibling — is read directly on-chain on Base, so the same pure engine drives it with no subgraph dependency.

### Benchmarks

| Endpoint | Description |
|----------|-------------|
| `GET /api/benchmarks` | Base-100 buy-and-hold benchmark returns (BTC/ETH/SOL + ETH-USDC 50/50,60/40,70/30 + ETH-BTC 50/50) |
| `GET /api/benchmarks/series?days=` | On-demand series from CoinGecko |
| `GET /api/benchmarks/history?days=` | Series from persisted daily snapshots |

## Architecture

```
MCP Client (Claude, GPT, Gemini)  /  REST clients
    │ JSON-RPC over HTTP          │ HTTP
    ▼                             ▼
Nexus Core (FastAPI + FastMCP)
├── Regime Engine (engine/regime)
│   ├── Core signals: Gold/SPX vs 200WMA, real rates, DXY, VIX, credit spreads (BBB OAS)

## Architecture

│   └── 5 regime states (Growth, Transition, Hard Asset, Deflation, Repression)
├── Scoring (engine/scoring/emf)
│   └── 8-check durability scoring + confidence tiers (SEC EDGAR fundamentals)
├── Options Pricing (engine/pricing)
│   └── Black-Scholes price + Greeks, covered-call/CSP/collar overlays,
│       collar-book sizing + executable-fill haircut worksheet
├── LP Analytics (engine/lp/uniswap_v3.py)
│   └── Pure CLMM math: tick math, get_amounts_for_liquidity, exact IL, fee APR
│       (protocol-agnostic — reused across ethereum/base/optimism/polygon)
├── Benchmarks (engine/benchmarks.py)
│   └── Base-100 buy-and-hold compositions
├── Planning (engine/planning)
│   └── PII-free planning math: Monte Carlo, goals, cash flow, healthcare/LTC stress, taxable-first waterfall, inherited IRA, Roth/IRMAA, versioned tax-table provider with source/last-verified assumption metadata
├── Data Clients (data/)
│   ├── market/   yfinance, MBOUM, MarketStack, CoinGecko + cache + composite
│   ├── macro/    FRED, EIA, BEA, Treasury
│   ├── edgar/    SEC fundamentals (XBRL)
│   ├── derivatives/  Deribit
│   └── onchain/  DeBank, Tatum, The Graph, Merkl, vaults.fyi, DefiLlama, Jupiter
├── Persistence (data/db.py, data/snapshots.py)
│   └── asyncpg → PostgreSQL (daily benchmark and regime snapshots)
├── Jobs (jobs/daily_snapshot.py)
└── MCP Tool Registry (mcp/server)
    ├── @mcp.tool() decorator pattern
    └── Pluggable ResponseFilter hooks (adopter-supplied auth / PII / audit)
```

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the signal ensemble, regime-state table, 8-check definitions, and the `ResponseFilter` tiering hook.

`emf` in module and path names (for example `engine/scoring/emf`) is the short
internal name of Protocol Wealth's regime and scoring framework.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the signal ensemble, the
regime states, the eight scoring checks and the `ResponseFilter` hook.

## Thresholds are published here

The regime thresholds and the scoring thresholds that Protocol Wealth uses are
in this repository: `src/nexus_core/engine/regime/thresholds.py` for the regime
classifier, and the check modules under `src/nexus_core/engine/scoring/emf/`
for scoring. They were fit to the firm's own signal sources; re-fit them if
yours differ.

API keys, client data and the firm's own workflows are not in this repository.

## Configuration

All configuration is by environment variable. Every variable is optional; the
service runs without any of them, with reduced data coverage.

| Variable | Effect |
|----------|--------|
| `HOST` · `PORT` | Bind address and port for `nexus-core serve` (defaults `0.0.0.0` and `8080`) |
| `FRED_API_KEY` | Enables `/api/economic/*` and the macro signals for `/api/regime` |
| `MBOUM_API_KEY` | Adds MBOUM as a market-data fallback and enables the equity option routes |
| `MARKETSTACK_API_KEY` | Adds MarketStack as a market-data fallback |
| `COINGECKO_API_KEY` | Raises CoinGecko rate limits (works keyless too) |
| `EIA_API_KEY` | EIA energy and commodity macro data |
| `BEA_API_KEY` | Bureau of Economic Analysis macro data |
| `DEBANK_API_KEY` | Enables `/api/wallet` (DeBank) |
| `TATUM_API_KEY` | Enables `/api/chain` and LP uncollected-fee lookups |
| `VAULTSFYI_API_KEY` | Enables `/api/vaults` (vaults.fyi) |
| `THEGRAPH_API_KEY` | Enables `/api/lp` (The Graph) |
| `NEXUS_SEC_USER_AGENT` | The `User-Agent` sent to SEC EDGAR. Set it to your own contact string; the default names Protocol Wealth |
| `DATABASE_URL` | Persistence, `/api/benchmarks/history` and `/api/regime/history` (`503` when unset) |
| `UPSTASH_REDIS_REST_URL` · `UPSTASH_REDIS_REST_TOKEN` | Read only by the `UpstashCache` helper in `src/nexus_core/data/cache.py`, which the service does not use yet |
| `MCP_OAUTH_SIGNING_KEY` | Enables stateless OAuth for remote MCP clients; omit it to leave `/mcp` open |
| `NEXUS_MCP_CLIENT_SECRETS` | Comma-separated secrets (or `sha256:<hex>` digests) for the OAuth `client_credentials` grant; unset turns that grant off |
| `NEXUS_PUBLIC_MCP_PROFILE` | `full` (default) or `demo`; `demo` limits `/mcp` to closed-world calculation tools |
| `NEXUS_ACCESS_MODE` | `public` (default), `restricted` or `iam`. `restricted` requires a service key on `/api/*` and the planning gateway paths. `iam` requires a Google-signed ID token from an allow-listed service account on every path except `/health` |
| `NEXUS_API_KEYS` | For `restricted` mode: comma-separated raw service keys (at least 32 characters) or `sha256:<64 hex digits>` digests. An empty or invalid value fails at startup |
| `NEXUS_IAM_AUDIENCE` · `NEXUS_IAM_ALLOWED_EMAILS` | For `iam` mode: the expected token audience and the comma-separated service-account emails allowed to call. Both are required in that mode |
| `NEXUS_RATE_LIMIT_PER_MIN` | Per-IP request budget (default `60`). `/health` and the MCP transport path are exempt |
| `NEXUS_CORS_ORIGINS` | Comma-separated CORS allow-list (default `*`) |

A browser application should call its own backend, so a service key never
reaches the browser.

## Documentation

- [Changelog](CHANGELOG.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Onchain accounting contract](docs/ONCHAIN-ACCOUNTING.md)
- [Deployment](DEPLOY.md): how Protocol Wealth deploys its own instance
- [Attribution](docs/attribution.md) and [third-party licenses](THIRD_PARTY_LICENSES.md)
- [Contributing](CONTRIBUTING.md) · [Code of Conduct](CODE_OF_CONDUCT.md) · [Security](SECURITY.md)
- Open work is tracked in [GitHub Issues](https://github.com/Protocol-Wealth/nexus-core/issues)

## Credits

Nexus Core does not bundle third-party source code. The libraries its code
imports:

- [PyPortfolioOpt](https://github.com/PyPortfolio/PyPortfolioOpt) (MIT): mean-variance, Black-Litterman, HRP, discrete allocation
- [Riskfolio-Lib](https://github.com/dcajasn/Riskfolio-Lib) (BSD-3-Clause): risk parity and CVaR optimization
- [edgartools](https://github.com/dgunning/edgartools) (MIT): SEC filings
- [yfinance](https://github.com/ranaroussi/yfinance) (Apache-2.0): market data
- [transformers](https://github.com/huggingface/transformers) (Apache-2.0): loads the [FinBERT](https://github.com/ProsusAI/finBERT) sentiment model (Apache-2.0) at run time
- [FastAPI](https://github.com/fastapi/fastapi) (MIT) and [FastMCP](https://github.com/PrefectHQ/fastmcp) (Apache-2.0): the web service and the MCP server

[THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) lists every declared
dependency with its license, and [docs/attribution.md](docs/attribution.md)
says where each is used and names prior art we learned from. Thank you to the
maintainers of these projects.

## License

Apache License 2.0. See [LICENSE](LICENSE), [NOTICE](NOTICE) and
[PATENTS](PATENTS). Third-party packages keep their own licenses.

## Contributing

Contributions are welcome. Every commit needs a `Signed-off-by:` line
certifying the [Developer Certificate of Origin](https://developercertificate.org/):

```bash
git commit -s -m "feat: your change"
```

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Related

- [PWOS Core](https://github.com/Protocol-Wealth/pwos-core): a sibling open-source repository from Protocol Wealth
- [Protocol Wealth](https://protocolwealthllc.com)
