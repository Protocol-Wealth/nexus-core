# AGENTS.md — nexus-core

This file and the existing code in this repository govern work here. Standards an
agent brings from outside the repository (for example a maintainer's
`~/projects/AGENTS.md`) may add to them but never override them. This file is only
what is specific to this repository. It does not describe what is live.

When a repository's documentation and its existing code disagree, follow the
conventions used in the existing code, and in your final reply point out each
inconsistency you found. (Rule from [arXiv 2610.30571](https://arxiv.org/abs/2610.30571),
as adopted in [hsi-operator's AGENTS.md](https://github.com/rivendale/hsi-operator/blob/main/AGENTS.md).)

**This repository is public**, and so is its git history: deleting a file does not
unpublish it. Keep client data, PII, account identifiers and firm-internal
configuration out of code, tests, fixtures, commit messages, issues and pull
requests. Keep production infrastructure identifiers out of docs and docstrings
too: the GCP project ID, service-account emails, VPC and subnet names, the Cloud
SQL instance, Secret Manager secret names and the `run.app` hostname. Use
placeholders (#322 scrubbed these; history still holds them).

**Merging does not publish.** `.github/workflows/publish-pypi.yml` runs only on
`release: published` and `workflow_dispatch`. Pull-request CI never exercises
it, so a change to it, including a bump of its SHA-pinned actions, is unverified
until the next real release.

Workflow and DCO live in [`CONTRIBUTING.md`](CONTRIBUTING.md). Public surface
and install guidance live in [`README.md`](README.md). Deploy procedure lives
in [`DEPLOY.md`](DEPLOY.md).

## What this is

nexus-core is an open-source, read-only, **educational** financial-calculation
library and self-hostable service (Apache-2.0, Python 3.12, FastAPI + FastMCP).
It holds **no client data and no PII**. Nothing here is investment advice.
Published by Protocol Wealth, LLC (SEC-registered RIA), which runs its own
private deployment. Published to PyPI as `pw-nexus-core`.

Sibling: [`pwos-core`](https://github.com/Protocol-Wealth/pwos-core) — TypeScript
compliance primitives. **Math + analytical engine lives here; data shapes +
audit/compliance primitives live in pwos-core.** Do not port primitives across
that boundary. Private Protocol Wealth repositories stay closed: do
not port code from those into here, or vice versa.

### Layout

- `src/nexus_core/app/` — HTTP API + MCP-over-HTTP deployment. `main.py`
  is the `create_app()` factory; one `build_*_router` per module.
- `src/nexus_core/engine/` — pure analytical engines: `regime/`, `scoring/`
  (eight checks), `pricing/`, `lp/`, `planning/`. `emf` in module and path
  names is the short internal name of the regime and scoring framework.
- `src/nexus_core/data/` — provider clients (`market/`, `macro/`, `edgar/`,
  `derivatives/`, `onchain/`); all sync `httpx`.
- `src/nexus_core/mcp/server/` — FastMCP tool registry.
- `src/nexus_core/jobs/daily_snapshot.py` — Cloud Run Job entrypoint (benchmark
  snapshot).
- `src/nexus_core/disclaimers.py` — the single source of truth for disclaimer copy.
- `tests/` — `test_<module>.py` mirroring source; hermetic.
- `examples/` — runnable stubs; they must run without network credentials.

## Commands

```bash
pip install -e ".[dev,serve]"   # what CI installs; deployed surface + dev tooling

pytest                          # full suite; hermetic, no network/keys needed
ruff check src/ tests/          # lint (line-length 100, target py312)
ruff format --check src/ tests/ # formatting (pinned Ruff version)
mypy --strict src/nexus_core/   # types
```

All four (pytest, Ruff lint and format, `mypy --strict`) must pass before opening a PR — CI
gates on them (`.github/workflows/ci.yml`), alongside the SPDX-header and
license-compliance checks.

`[dev]` is tooling only (pytest, ruff, mypy). Without `[serve]` there is no
`fastmcp`, so `mypy --strict src/nexus_core/` cannot type-check the MCP server.
Modular extras are declared in `pyproject.toml` `[project.optional-dependencies]`
and documented in README § Installation.

```bash
nexus-core serve     # HTTP API + MCP-over-HTTP; binds 0.0.0.0:8080 by default
nexus-core mcp       # MCP server over stdio (local MCP clients)
nexus-core snapshot  # daily benchmark snapshot (Cloud Run Job entrypoint)
nexus-core --version
```

`serve` honors `HOST`/`PORT` (Cloud Run supplies `PORT`). `snapshot` writes the
day's benchmark prices to the database and exits.

No env vars are required; every external integration degrades to `None`/empty/`503`
when its key is absent. A free `FRED_API_KEY` sharpens the macro signals.
`MCP_OAUTH_SIGNING_KEY` is optional and only enables the transparent-OAuth
flow for remote MCP clients; omit it for local open `/mcp`. Access-related vars:
`NEXUS_PUBLIC_MCP_PROFILE` (`full` default or `demo`), `NEXUS_ACCESS_MODE`
(`public` default, `restricted` or `iam`), `NEXUS_API_KEYS` (raw keys or
`sha256:<hex>` digests, for `restricted`), `NEXUS_IAM_AUDIENCE` and
`NEXUS_IAM_ALLOWED_EMAILS` (both required for `iam`). Full optional-variable list is in README § Configuration.

### Adding a regime signal, scoring check, HTTP route, or MCP tool

- **Regime signal** → `src/nexus_core/engine/regime/` (`signals.py` +
  `signal_fetcher.py`). **Scoring check** → `src/nexus_core/engine/scoring/`
  (`checks.py` / `emf/`). Tests live under `tests/test_<name>.py`. If the change
  touches the engine contract, update [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
  in the same PR.
- **HTTP route:** add or extend a `build_*_router(...)` factory under
  `src/nexus_core/app/`, then wire it in `app/main.py`'s `create_app()`. Keep
  handlers sync, set an explicit `Cache-Control`, and degrade to 503 (not 500)
  when a required key/provider is absent. Tools compose over the engines — do
  not reimplement engine logic at the route layer.
- **MCP tool:** add to `src/nexus_core/mcp/server/` with
  `@mcp.tool(annotations=_RO_OPEN)` (or `_RO_CLOSED` for pure compute). Attach
  the disclaimer via `_ok`/`_err`. Deployment-specific tools inject via
  `build_server(..., extra_tools=...)` from `app/mcp_mount.py`. Tests use
  `create_app(enable_mcp=False, market=<fake>)` to exercise REST without
  upstreams.

## Endpoint access

A deployment in `restricted` mode with MCP OAuth enabled is a split surface.
**Do not read it as one answer.** Three groups:

| group | example | unauthenticated |
|---|---|---|
| open | `/`, `/health`, the docs | `200` |
| service-key gated | `/api/*`, legacy `/mcp/tools*` | `401 {"error":"unauthorized"}` |
| native MCP, OAuth | `POST /mcp` | `{"error":"invalid_token"}` **plus** a `WWW-Authenticate: Bearer resource_metadata=".../.well-known/oauth-protected-resource/mcp"` header |

REST/JSON calculation paths (`/api/*`, `/api/planning/tools/*`, and legacy
`/mcp/tools/*`) are service-key gated with `NEXUS_ACCESS_MODE=restricted` +
`NEXUS_API_KEYS`; the calling service holds the key. Browser apps should call
their own backend routes and must not embed service credentials. With
`NEXUS_ACCESS_MODE=iam`, every path except `/health` (native `/mcp` included)
requires a Google-signed ID token from an allow-listed service account.

`src/nexus_core/app/access_gate.py` applies the mode. The code default is
`public`; a deployment's environment overrides it. Check the service, not
`access_mode()`.

**`invalid_token` on `POST /mcp` is not evidence the surface is private.** It is
the OAuth handshake starting: the `WWW-Authenticate` header points at the
resource-metadata document, and a remote MCP client that completes the flow gets
in with no service key and no login. In `public` and `restricted` modes the
access gate does not cover native MCP. Citing that response as proof of privacy misleads an agent about which
endpoints actually need credentials.

Do not describe the whole surface as "public, read-only": the posture is
read-only, and access is split as above.

Private ingestion stays outside this repo. Nexus may receive only
de-identified candidate symbols, screened fields, and caller-supplied
option-chain facts for calculation.

Path catalog and cache notes live in [`README.md`](README.md). MCP endpoint:
`/mcp` on a running service; the authoritative tool list is `tools/list`. The
service also serves a setup guide at `/mcp-guide` and an agent site map at
`/llms.txt`.

New MCP tools: read-only, `ToolAnnotations(read_only_hint=True)`, a rich routing
docstring, and never embed credentials or env-var names in the description.

## Boundaries

Hard NOs. Each is enforced by review + tooling where possible.

- **No PII or secrets** anywhere — code, tests, fixtures, examples, commit
  messages. Planning inputs are de-identified (age, never date of birth);
  the planning gateway rejects a fixed list of identity field names
  (`IDENTITY_KEYS` in `src/nexus_core/app/planning/contract.py`).
- **No public write endpoints / no HTTP-triggered state mutation.** The posture
  is read-only; the only writer is the daily snapshot job.
- **No AGPL / GPL-3.0 / SSPL dependencies** (the license-compliance Action fails
  the build otherwise).
- **No third-party code copied.** The projects under "Prior art we learned
  from" in [`docs/attribution.md`](docs/attribution.md) may be studied; bytes
  may not be copied. Clean-room re-derivation only.
- **No client-specific values.** The published calibration is in source (see
  the two bullets on thresholds below); nothing specific to a client belongs
  here.
- **Disclaimers come from `disclaimers.py`** — never hand-write one. Every new
  output surface imports the appropriate variant.
- **Do not weaken the not-advice posture.** Outputs are educational signals, not
  recommendations. Confidence tiers are probabilistic labels, never buy/sell/hold;
  never emit a tier on insufficient evaluated checks.
- **The regime and scoring framework's definitions are governed** (regime states, layer model,
  thresholds, 8-check set, confidence tiers). Changing them is an owner
  decision, not a routine edit — stop and ask.
- **Do not change the calibrated threshold/decay/weight values casually.** These
  are Protocol Wealth's published calibration (the values are published in this
  repository); there is no private companion. `src/nexus_core/engine/regime/thresholds.py` is
  the single source of truth.
- **Do not add a new regime state.** The 5-state model (Growth / Transition /
  Hard Asset / Deflation / Repression) is a governed definition; expanding it requires
  architecture-level review, not a contributor PR.
- **Do not compute scoring across regime states inside a signal module.** Regime
  classification is one stage; scoring composes on top. Keep the stages separate.
- **Patent wording.** The only patent statement is "Patent pending (provisional
  applications filed)": one line in `README.md` and one in
  `src/nexus_core/__init__.py`; [`PATENTS`](PATENTS) names the application and
  carries the pledge. Do not remove those, add badges, repeat the notice, or
  author claims of a different IP posture in this repo.
- **No backwards-compat shims for hypothetical adopters.** This is a scaffold
  framework — adopters take it at the version they fork. Don't add deprecation
  paths or compat layers that aren't load-bearing for current production use.
- **Do not add routes or tools that mutate state** (DB writes from HTTP, external
  API POSTs) without architecture-level review — writes happen only in the Cloud
  Run Job.
- **Do not embed credentials, endpoints, or environment-variable names** in
  tool/route descriptions.

### Conventions (non-negotiable)

- **SPDX header on every new `.py`** (CI-enforced):
  ```python
  # SPDX-License-Identifier: Apache-2.0
  # Copyright 2026 Protocol Wealth, LLC and contributors.
  ```
- **DCO sign-off on every commit:** `git commit -s`. Conventional-commit prefixes.
  *Verifying this on a pull request:* read the PR head, not the checkout —
  `gh api repos/$REPO/pulls/$N/commits --jq '.[].commit.message'`. A CI checkout
  of a PR lands on `refs/pull/N/merge`, an ephemeral merge commit GitHub
  synthesizes, so `git show -s --format='%(trailers)' HEAD` returns empty for
  every PR regardless of what the author signed. That has produced four false
  "missing DCO sign-off" findings here (#296, #297, #302, #303).
- **Sync handlers + sync `httpx`.** REST handlers are sync `def` (FastAPI
  threadpools them). Only `asyncpg` DB code is `async`.
- **pydantic v2 for boundary validation** (`BaseModel`, `ConfigDict`, `Field`).
- **Heavy/optional deps are lazy-imported** inside functions and gated behind a
  `pyproject.toml` extra. Keep them off the core import path. No `scikit-learn`.
- **New dep ⇒ a license-name comment** in `pyproject.toml`.
- **One concept per file.** `snake_case.py` modules.
- **Tests under `tests/test_<module>.py`** matching source file names. Hermetic —
  no network calls, no live data, no API keys, no real adopter credentials.

## Deploy and CI

- **CI** (`.github/workflows/ci.yml`): `pip install -e ".[dev,serve]"`, then
  `ruff check src/ tests/`, `ruff format --check src/ tests/`,
  `mypy --strict src/nexus_core/`, then
  `pytest -q --cov=src/nexus_core --cov-fail-under=80` (plain `pytest` does not
  enforce the coverage floor; run this form to reproduce the gate). SPDX headers: `.github/workflows/spdx-headers.yml`.
  License scan: `.github/workflows/license-compliance.yml`. `ci.yml` is also
  callable (`workflow_call`): `deploy.yml` runs it as its pre-deploy gate.
- **Deploy:** a merge to `main` deploys the web service
  (`.github/workflows/deploy.yml`):
  - it runs the CI gate and skips a stale commit;
  - it changes only the image, verifying the HTTP GET startup probe on `/health`
    and waiting for `Ready=True` and `ContainerHealthy=True` before moving traffic from 0% to 100%;
  - it runs as `nexus-core-deployer` through WIF.

  Agents never deploy by hand. `gcloud run deploy --source` is an emergency
  path only. [`DEPLOY.md`](DEPLOY.md) owns the procedure, including the
  snapshot Job, which is still deployed by hand, and the Scheduler. The snapshot is a Cloud Run Job (`nexus-core
  snapshot`), not an HTTP route. Secrets live in Secret Manager — no credentials
  in config or code.
- **Rate limit:** in-process limiter in `src/nexus_core/app/ratelimit.py`;
  `/health` and the MCP transport (`_is_transport_path`) are exempt;
  `/mcp/tools/*` and `/mcp-guide` are not.
- **Transparent MCP OAuth:** `src/nexus_core/app/mcp_oauth.py` is stateless and
  anonymous when `MCP_OAUTH_SIGNING_KEY` is set.

Report vulnerabilities privately to **security@protocolwealthllc.com** — see
[`SECURITY.md`](SECURITY.md). Do not open public issues for security reports.

## Things that have bitten

- **`pip install -e ".[dev]"` is not the gate.** CI and a clean type-check need
  `pip install -e ".[dev,serve]"` so `fastmcp` is present.

