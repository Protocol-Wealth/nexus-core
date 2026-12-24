# Examples

Runnable examples for Nexus Core. Install the package first; the distribution
is `pw-nexus-core` (the bare `nexus-core` name on PyPI is an unrelated
project).

## No network, no keys

- **`basic_regime.py`**: regime classification with stub data providers. Shows
  the `RegimeCode`, `RegimeThresholds` and `RegimeEngine` flow.
- **`basic_scoring.py`**: scoring with custom checks, the three enhancements
  (consistency, base rate, adversarial brief) and the formatters.
- **`deterministic_replay.py`**: classifies the same synthetic signals twice
  with the same `as_of` date and asserts the two results are byte-identical.
- **`mcp_server.py`**: runs nexus-core as an MCP server over stdio with stub
  data. Install `pw-nexus-core[mcp]` first.

```bash
# From the repository root, after pip install -e .
python examples/basic_regime.py
python examples/basic_scoring.py
python examples/deterministic_replay.py

# MCP server (requires pip install -e ".[mcp]")
python examples/mcp_server.py
```

## Agents over a server you run

Four examples drive a nexus-core MCP server through an agent SDK. They talk to
a server you start yourself (`nexus-core serve`, full tool profile) at
`http://127.0.0.1:8080/mcp/`; set `NEXUS_MCP_URL` to use another. They are
written against one vendor's agent SDK as an illustration and need that
vendor's API key; any MCP client can call the same tools.

- **`planning_agent.py`**: a retirement question end to end: current regime,
  capital-market assumptions, Monte Carlo decumulation, tax-aware withdrawal.
- **`crypto_options_agent.py`**: the settlement-aware covered-call
  illustrations: regime-tilted strike (`crypto_regime_overwrite`), IV term
  structure, coin-yield illustration, protective put and collar, and a
  spot-shock stress. Inputs are public, illustrative parameters only (a coin, a
  strike, a tenor).
- **`roth_irmaa_agent.py`**: the composite Roth-conversion and IRMAA tool
  (`analyze_roth_conversion`) for a two-year conversion under both the bracket
  and the projected IRMAA ceilings. Inputs are birth years and aggregated
  balances.
- **`stock_research_agent.py`**: one equity through the regime classifier and
  the eight scoring checks (`current_regime`, `regime_signals`, `score_asset`),
  with price and rate context. Valuation, analyst consensus, forward estimates,
  equity implied volatility and news are printed as explicit gap lines; tools
  for those do not exist in this repository. The output is a confidence-tiered
  assessment, not a buy or sell call.

```bash
pip install "pw-nexus-core[serve]"
nexus-core serve                 # in another terminal; listens on port 8080
pip install claude-agent-sdk     # not a nexus-core dependency
export ANTHROPIC_API_KEY=...     # the SDK's key, not a nexus-core setting
python examples/planning_agent.py
python examples/crypto_options_agent.py
python examples/roth_irmaa_agent.py
python examples/stock_research_agent.py
```

Everything here is an educational illustration. Nothing in these examples is
investment, tax, legal or financial advice.

Contributions welcome: see [CONTRIBUTING.md](../CONTRIBUTING.md).
