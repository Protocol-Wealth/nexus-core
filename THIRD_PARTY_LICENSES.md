# Third-Party Licenses

Nexus Core does not bundle the source code of the packages it depends on. It
declares them in [`pyproject.toml`](pyproject.toml); pip installs each one from
its own distribution, under its own license. This file lists every dependency
`pyproject.toml` declares, outside the `dev` extra, with the license that
package reports in its PyPI metadata (checked 2026-12-24).

`pyproject.toml` is the source of truth for what is declared. To see the
licenses of what is installed in your own environment, including packages
pulled in indirectly, run:

```bash
pip install pip-licenses
pip-licenses --format=markdown
```

If you find an omission or error, please open an issue.

## Core dependencies

| Package | License |
|---------|---------|
| [fastapi](https://github.com/fastapi/fastapi) | MIT |
| [python-multipart](https://github.com/Kludex/python-multipart) | Apache-2.0 |
| [uvicorn](https://uvicorn.dev/) | BSD-3-Clause |
| [pydantic](https://github.com/pydantic/pydantic) | MIT |
| [httpx](https://github.com/encode/httpx) | BSD-3-Clause |
| [structlog](https://github.com/hynek/structlog) | MIT OR Apache-2.0 |
| [asyncpg](https://github.com/MagicStack/asyncpg) | Apache-2.0 |
| [PyJWT](https://github.com/jpadilla/pyjwt) | MIT |
| [cryptography](https://github.com/pyca/cryptography) (through `pyjwt[crypto]`) | Apache-2.0 OR BSD-3-Clause |
| [pandas](https://github.com/pandas-dev/pandas) | BSD-3-Clause |
| [numpy](https://github.com/numpy/numpy) | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 |
| [scipy](https://github.com/scipy/scipy) | BSD-3-Clause; its wheels also bundle components under other licenses, listed in its license file |

## Optional extras

| Extra | Package | License | Imported by this repository's code |
|-------|---------|---------|-------------------------------------|
| `optimization`, `serve` | [PyPortfolioOpt](https://github.com/PyPortfolio/PyPortfolioOpt) | MIT | yes |
| `optimization` | [Riskfolio-Lib](https://github.com/dcajasn/Riskfolio-Lib) | BSD-3-Clause | yes |
| `optimization` | [skfolio](https://github.com/skfolio/skfolio) | BSD-3-Clause | no |
| `pricing` | [QuantLib](https://github.com/lballabio/QuantLib) | BSD-3-Clause | no |
| `edgar` | [edgartools](https://github.com/dgunning/edgartools) | MIT | yes |
| `edgar` | [arelle-release](https://github.com/Arelle/Arelle) | Apache-2.0 | no |
| `edgar` | [sec-parser](https://github.com/alphanome-ai/sec-parser) | MIT | no |
| `edgar` | [sec-edgar-downloader](https://github.com/jadchaar/sec-edgar-downloader) | MIT | no |
| `market`, `serve` | [yfinance](https://github.com/ranaroussi/yfinance) | Apache-2.0 | yes |
| `mcp`, `serve` | [fastmcp](https://github.com/PrefectHQ/fastmcp) | Apache-2.0 | yes |
| `ai` | [FinRL](https://github.com/AI4Finance-Foundation/FinRL) | MIT | no |
| `ai` | [transformers](https://github.com/huggingface/transformers) | Apache-2.0 | yes |
| `ai` | [torch](https://github.com/pytorch/pytorch) | Apache-2.0 AND Apache-2.0 WITH LLVM-exception AND BSD-2-Clause AND BSD-3-Clause AND BSL-1.0 AND ISC AND MIT AND Zlib | no (used through transformers) |
| `onchain` | [web3](https://github.com/ethereum/web3.py) | MIT | no |

The `ai` extra's sentiment wrapper loads the
[FinBERT](https://github.com/ProsusAI/finBERT) model (Apache-2.0) by name at
run time. The model is downloaded by the user's own environment and is not
part of this repository or its distributions.

## Reporting License Issues

If you believe this project infringes any third-party license or intellectual
property right, please open an issue at
https://github.com/Protocol-Wealth/nexus-core/issues or email
legal@protocolwealthllc.com.
