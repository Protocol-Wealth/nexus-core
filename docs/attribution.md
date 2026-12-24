# Attribution

Where the libraries, data and methods in Nexus Core come from.
[`pyproject.toml`](../pyproject.toml) is the source of truth for dependencies,
and [THIRD_PARTY_LICENSES.md](../THIRD_PARTY_LICENSES.md) lists each one with
its license. Nexus Core does not bundle third-party source code.

## Libraries the code imports

| Library | License | Where it is used |
|---------|---------|------------------|
| [PyPortfolioOpt](https://github.com/PyPortfolio/PyPortfolioOpt) | MIT | `engine/optimization/` (`pypfopt_wrapper.py`, `black_litterman.py`, `discrete.py`) and the `optimize_allocation` planning tool |
| [Riskfolio-Lib](https://github.com/dcajasn/Riskfolio-Lib) | BSD-3-Clause | `engine/optimization/riskfolio_backend.py` |
| [edgartools](https://github.com/dgunning/edgartools) | MIT | `data/edgar/edgartools_wrapper.py` |
| [yfinance](https://github.com/ranaroussi/yfinance) | Apache-2.0 | `data/market/yfinance_provider.py` |
| [transformers](https://github.com/huggingface/transformers) | Apache-2.0 | `ai/sentiment/finbert_wrapper.py`, which loads the [FinBERT](https://github.com/ProsusAI/finBERT) model (Apache-2.0) by name at run time; the model is not bundled |
| [fastmcp](https://github.com/PrefectHQ/fastmcp) | Apache-2.0 | `mcp/server/` and `app/mcp_mount.py` |
| fastapi, uvicorn, pydantic, httpx, asyncpg, PyJWT, numpy, pandas, scipy | see THIRD_PARTY_LICENSES.md | the web service, the data clients and the engines |

The optimization, EDGAR, market-data and sentiment libraries are optional
extras and are imported lazily, so the core package works without them.

## Declared as optional extras, not imported yet

These packages are installed by an extra, and no module in this repository
imports them: skfolio (`optimization`), QuantLib (`pricing`), arelle-release,
sec-parser and sec-edgar-downloader (`edgar`), FinRL (`ai`), web3 (`onchain`).
torch (`ai`) is used only through transformers. structlog is a core dependency
that no module imports.

## Data providers

The data clients under `data/` call public or keyed HTTP APIs with `httpx`.
They use no vendor SDK and copy no vendor code: FRED, EIA, BEA and the U.S.
Treasury (macro); SEC EDGAR (fundamentals); MBOUM, MarketStack and CoinGecko
(market data, beside yfinance); Deribit (crypto options); DeBank, Tatum, The
Graph, Merkl, vaults.fyi, DefiLlama and Jupiter (onchain data).

## Methods

The regime classifier and the eight scoring checks are Protocol Wealth's own
work. The published sources each scoring check draws on (for example the
Piotroski F-Score and the Hurst exponent) are recorded in code, in
`CHECK_METADATA` in `src/nexus_core/engine/scoring/attribution.py`, so scored
output can cite them.

## Prior art we learned from (not dependencies)

No code from these projects is in this repository.

- [OpenBB](https://github.com/OpenBB-finance/OpenBB): data-aggregation
  patterns, one interface over several market-data providers (noted in
  `src/nexus_core/data/market/__init__.py`).
- [Rotki](https://github.com/rotki/rotki) (AGPL-3.0): an existing open-source
  onchain accounting tool. The accounting method here was re-derived from
  public accounting rules and protocol specifications (noted in
  `src/nexus_core/app/accounting/contract.py`).

## Adding a dependency

1. Check the license in the package's own metadata (`pip-licenses`, or the
   project's LICENSE file). MIT, Apache-2.0, BSD, MPL-2.0 and ISC are fine.
   GPL-3.0, AGPL-3.0 and SSPL packages are not accepted as dependencies.
2. Add the dependency to the right extra in `pyproject.toml` with a `>=` floor
   and a license-name comment.
3. Add a row to THIRD_PARTY_LICENSES.md and, if code imports it, to the first
   table above.

## License check in CI

A CI job (`.github/workflows/license-compliance.yml`) lists the licenses of the
installed core dependencies with pip-licenses and fails on GPL-3.0, AGPL-3.0
or SSPL. It does not yet scan optional extras (issue
[#353](https://github.com/Protocol-Wealth/nexus-core/issues/353)).

If you believe an attribution is missing or a license is misidentified, please
open an issue.
