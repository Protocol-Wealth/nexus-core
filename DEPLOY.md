# Deploying nexus-core

This document describes Protocol Wealth's own deployment of nexus-core on
Google Cloud. It is a worked example with placeholders, not a supported hosting
recipe, and nothing in the code requires this platform. The firm's live
settings (environment variables, access mode, ingress) are managed outside this
repository and can differ from the commands shown here. To run nexus-core
yourself, the "Local run" and "Container build" sections are enough.

The deployable application lives in
[`src/nexus_core/app/`](src/nexus_core/app/). It serves read-only calculations and stored histories.

Three deployable units make up the system:

1. **The web service** (`nexus-core serve`) — the HTTP API.
2. **The snapshot job** (`nexus-core snapshot`) — a Cloud Run Job that writes the
   daily benchmark-price and regime snapshots. It is **not** an HTTP route.
3. **The scheduler** — a Cloud Scheduler job that triggers the snapshot job once a
   day using an OAuth service-account identity (no shared secret).

## What gets deployed

`nexus-core serve` (the container `CMD`) starts a [uvicorn](https://uvicorn.dev/)
server hosting the FastAPI application from `nexus_core.app:create_app`:

| Path | Description |
|------|-------------|
| `GET /health` | Liveness probe |
| `GET /health/db` | Database connectivity probe |
| `GET /api/regime/history` | Stored regime classifications |
| `GET /api/regime` | Current macro regime classification |
| `GET /api/regime/signals` | Raw regime signal readings |
| `GET /api/score/{ticker}` | Eight-check scoring (SEC EDGAR fundamentals) |
| `GET /api/benchmarks/history?days=` | Benchmark returns from persisted daily snapshots |
| `GET /api/planning/tools`, `POST /api/planning/tools/{tool_id}` | PII-free planning REST gateway; `GET` returns the contract version and the current tool list |
| `GET /api/accounting/tools` | De-identified accounting tool discovery and contract-version handshake |
| `POST /api/accounting/tools/{tool_id}` | Accounting tools: pricing, decoding, account-scoped FIFO/replay, and PnL |

There is **no client data** and **no write endpoint**: the daily snapshot runs
as a Cloud Run Job, not an HTTP route. In `restricted` mode, `/api/*` and
`/health/db` require a service API key supplied by the calling service.
Accounting also requires a UUID in `X-PW-Audit-Id`. In `iam` mode every path except `/health`
requires a Google-signed ID token from an allow-listed service account.

## Configuration

All configuration is environment-driven. Every provider key is optional; the app
runs without any of them, degrading each integration gracefully to
`None` / empty / `503` when its key is absent.

| Variable | Effect | Secret |
|----------|--------|--------|
| `FRED_API_KEY` | Enables macro signals for `/api/regime` | yes |
| `MBOUM_API_KEY` | Adds MBOUM as a market-data fallback. Optional; the commands below do not set it | yes |
| `MARKETSTACK_API_KEY` | Adds MarketStack as a market-data fallback | yes |
| `COINGECKO_API_KEY` | Raises CoinGecko limits; powers benchmarks (works keyless too) | yes |
| `EIA_API_KEY` | EIA energy data for regime inputs | yes |
| `BEA_API_KEY` | BEA economic data | yes |
| `DATABASE_URL` | Postgres persistence; powers `/api/benchmarks/history`, `/api/regime/history` and `/health/db` (histories return `503` when unset, the probe reports `unconfigured`) | yes |
| `NEXUS_SEC_USER_AGENT` | The `User-Agent` sent to SEC EDGAR; set it to your own contact string (the default names Protocol Wealth) | no |
| `NEXUS_ACCESS_MODE` | `public` (default), `restricted` or `iam`. `restricted` gates `/api/*` and `/health/db` with a service key; `iam` requires a Google-signed ID token on every path except `/health` | no |
| `NEXUS_API_KEYS` | Comma-separated random raw service keys (at least 32 characters) or `sha256:<64 hex digits>` digests; invalid or empty restricted-mode configuration fails at startup | yes when restricted |
| `NEXUS_IAM_AUDIENCE` · `NEXUS_IAM_ALLOWED_EMAILS` | `iam` mode only: the expected token audience and the comma-separated service-account emails allowed to call; both are required in that mode | no |
| `HOST` · `PORT` | Bind address (default `0.0.0.0`) and listen port (Cloud Run injects this; default `8080`) | no |

yfinance (keyless) and CoinGecko (keyless) work with zero configuration, so a
no-secrets deployment still serves regime classification.

## Local run

```bash
pip install -e ".[serve]"
nexus-core serve                 # port 8080 on all interfaces (set HOST to change)
nexus-core serve --port 9000     # override the port
nexus-core mcp                   # MCP server over stdio (for a local MCP client)
nexus-core snapshot              # run the daily snapshot job once (needs DATABASE_URL)
```

## Container build

```bash
docker build -t nexus-core .
docker run --rm -p 8080:8080 nexus-core
curl http://127.0.0.1:8080/health
```

The same image serves all three deployable units; only the `--command` / `--args`
differ between the web service and the snapshot job.

## Cloud Run deploy (canonical)

nexus-core runs on Google Cloud. The commands below use placeholders in angle
brackets (`<PROJECT_ID>`, `<SERVICE_ACCOUNT>`, `<VPC_NETWORK>`, `<VPC_SUBNET>`,
`<SQL_INSTANCE>`, `<SERVICE_URL>` and one `<..._SECRET>` name
per secret); substitute your own values. nexus-core deploys to Cloud Run from source — Cloud Build builds the `Dockerfile`
automatically.

**Prerequisites** (one-time, per project): `gcloud` CLI authenticated; the Cloud
Run, Cloud Build, Artifact Registry, Cloud SQL Admin, Secret Manager, and Cloud
Scheduler APIs enabled. The runtime service account is
`<SERVICE_ACCOUNT>@<PROJECT_ID>.iam.gserviceaccount.com`, granted `roles/cloudsql.client`
and `roles/secretmanager.secretAccessor`.

### 1. Secrets (Google Secret Manager)

All provider keys and the database URL live in Secret Manager. The runtime SA
reads them via `--set-secrets`. Create each once:

```bash
printf '%s' "YOUR_FRED_KEY"        | gcloud secrets create <FRED_KEY_SECRET> --data-file=-
printf '%s' "YOUR_MARKETSTACK_KEY" | gcloud secrets create <MARKETSTACK_KEY_SECRET> --data-file=-
printf '%s' "YOUR_COINGECKO_KEY"   | gcloud secrets create <COINGECKO_KEY_SECRET> --data-file=-
printf '%s' "YOUR_EIA_KEY"         | gcloud secrets create <EIA_KEY_SECRET> --data-file=-
printf '%s' "YOUR_BEA_KEY"         | gcloud secrets create <BEA_KEY_SECRET> --data-file=-
printf '%s' "YOUR_DATABASE_URL"    | gcloud secrets create <DATABASE_URL_SECRET> --data-file=-
```

Restricted REST/JSON mode reads a Secret Manager secret, `<API_KEY_DIGEST_SECRET>`,
managed outside this repository (for example by Terraform). It contains the
accepted `sha256:<hex>` digest list for `NEXUS_API_KEYS`. Do not mount the raw
service key on the service; the raw bearer key is held by the calling service.

### 2. Private database

Persistence is a private Cloud SQL instance, `<SQL_INSTANCE>`
(`POSTGRES_16`, private-IP-only on the `<VPC_NETWORK>` VPC, with automated
backups and deletion protection enabled). It has **no public IP**. The web
service reaches it via Direct VPC egress; the `DATABASE_URL` secret points at the
private address.

### 3. Deploy the web service

```bash
gcloud run deploy nexus-core \
  --source . \
  --region us-central1 \
  --ingress internal \
  --allow-unauthenticated \
  --min-instances 1 \
  --service-account <SERVICE_ACCOUNT>@<PROJECT_ID>.iam.gserviceaccount.com \
  --network <VPC_NETWORK> \
  --subnet <VPC_SUBNET> \
  --vpc-egress private-ranges-only \
  --add-cloudsql-instances <PROJECT_ID>:us-central1:<SQL_INSTANCE> \
  --set-env-vars "NEXUS_ACCESS_MODE=restricted" \
  --set-secrets "FRED_API_KEY=<FRED_KEY_SECRET>:latest,\
MARKETSTACK_API_KEY=<MARKETSTACK_KEY_SECRET>:latest,\
COINGECKO_API_KEY=<COINGECKO_KEY_SECRET>:latest,\
EIA_API_KEY=<EIA_KEY_SECRET>:latest,\
BEA_API_KEY=<BEA_KEY_SECRET>:latest,\
DATABASE_URL=<DATABASE_URL_SECRET>:latest,\
NEXUS_API_KEYS=<API_KEY_DIGEST_SECRET>:latest"
```

`--min-instances 1` keeps one instance always warm — it eliminates Cloud Run cold
starts (the regime endpoint dropped from ~8.6s cold to ~0.1s warm). Cost is the
idle instance running 24/7: ~$10–13/month at 1 vCPU + 1 GiB on the default
(CPU-throttled) billing. **Keep this flag on every deploy** — `gcloud run deploy`
preserves an existing min-instances when the flag is omitted, but include it so a
clean redeploy never silently drops back to scale-to-zero. Set to `0` to disable.

Direct VPC egress (`--network` / `--subnet` / `--vpc-egress`) plus
`--add-cloudsql-instances` is how the service reaches the private-only Cloud SQL
instance. Verify from inside the network.

```bash
curl https://<SERVICE_URL>/health
curl -H "Authorization: Bearer ${NEXUS_SERVICE_API_KEY}" https://<SERVICE_URL>/health/db
# Restricted REST/planning paths should 401 without the service key.
curl -i https://<SERVICE_URL>/api/planning/tools
curl -H "Authorization: Bearer ${NEXUS_SERVICE_API_KEY}" \
  https://<SERVICE_URL>/api/planning/tools
```

### 4. Deploy the snapshot job (Cloud Run Job)

The daily benchmark snapshot runs as a Cloud Run **Job** built from the same
source, invoking `nexus-core snapshot`. Jobs use `--set-cloudsql-instances`
(note: **not** `--add-cloudsql-instances`, which is the service-only form) and
only need the database URL plus CoinGecko:

```bash
gcloud run jobs deploy nexus-snapshot-job \
  --source . \
  --region us-central1 \
  --command nexus-core \
  --args snapshot \
  --service-account <SERVICE_ACCOUNT>@<PROJECT_ID>.iam.gserviceaccount.com \
  --network <VPC_NETWORK> \
  --subnet <VPC_SUBNET> \
  --vpc-egress private-ranges-only \
  --set-cloudsql-instances <PROJECT_ID>:us-central1:<SQL_INSTANCE> \
  --set-secrets "DATABASE_URL=<DATABASE_URL_SECRET>:latest,\
COINGECKO_API_KEY=<COINGECKO_KEY_SECRET>:latest,\
FRED_API_KEY=<FRED_KEY_SECRET>:latest,\
MARKETSTACK_API_KEY=<MARKETSTACK_KEY_SECRET>:latest"
```

> **`FRED_API_KEY` is REQUIRED on the job, not optional.** The job runs two legs: the
> benchmark snapshot (CoinGecko) and the **regime snapshot**. The regime leg reads real
> rates, DXY and credit spreads from FRED. `SignalFetcher` resolves each macro signal as
> `_fetch_x() or default_x`, so a missing key does **not** raise — it silently substitutes
> neutral priors (`real_rates=1.5`, `dxy=100.0`, `vix=20.0`, `credit_spreads=150.0`).
> That is fine on the serving path and **not** fine here: the row is written as an
> observation, fed back as the next day's `prior_regime` through the anchor hysteresis, and
> becomes the permanent record every accuracy and calibration measure is derived from.
> `run_regime_snapshot` therefore refuses to write when the macro provider is unconfigured
> and exits non-zero so the scheduler retries. MARKETSTACK is the market-data
> fallback behind the keyless yfinance primary (gold/SPX, VIX).

Run it manually to verify:

```bash
gcloud run jobs execute nexus-snapshot-job --region us-central1
```

### 5. Schedule the snapshot (Cloud Scheduler)

A Cloud Scheduler job triggers the snapshot job daily at **01:00
America/New_York** using an OAuth service-account identity — **no static token**.
The scheduler SA needs `roles/run.invoker` on the job:

```bash
gcloud scheduler jobs create http nexus-daily-snapshot \
  --location us-central1 \
  --schedule "0 1 * * *" \
  --time-zone "America/New_York" \
  --uri "https://us-central1-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/<PROJECT_ID>/jobs/nexus-snapshot-job:run" \
  --http-method POST \
  --oauth-service-account-email <SERVICE_ACCOUNT>@<PROJECT_ID>.iam.gserviceaccount.com
```

### Redeploy

**The web service deploys itself on every merge to `main`**
([`.github/workflows/deploy.yml`](.github/workflows/deploy.yml)). The workflow:

1. runs `ci.yml` as the gate;
2. skips if the commit is no longer the head of `main`;
3. builds the image and pushes it to `cloud-run-source-deploy/nexus-core:<sha>`;
4. creates a revision with **no traffic** and a `sha-<short>` tag, then checks
   `/health` on the tag URL;
5. moves 100% of traffic to the new revision and confirms that the serving
   revision runs that image.

Only the image changes; env vars, secrets, VPC and Cloud SQL settings stay as
they are on the service. A failed smoke check leaves the current revision
serving. Moving traffic to 100% also clears any manual traffic split. A manual
run (`workflow_dispatch` with the confirm box) redeploys the head of `main`.

When the repository variable `NEXUS_INTERNAL_SERVICE` is set, the workflow then
updates a second, private Cloud Run service to the same image (internal
ingress, `NEXUS_ACCESS_MODE=iam`) and fails the deploy if that service does not
end up on it. When the variable is unset the step is skipped.

The `gcloud run deploy nexus-core --source .` command from step 3 is for
emergencies only. The next merge to `main` replaces whatever it deployed.

`nexus-snapshot-job` is **not** covered by the workflow. Redeploy it by hand
with `gcloud run jobs deploy nexus-snapshot-job` from step 4 when job code
changes. The Cloud Scheduler job persists across redeploys.

## Notes

- `/api/regime` performs a live multi-symbol fetch on a cold cache (~10-30s
  first call); results are cached for 15 minutes thereafter.
- The database is private-only; persistence, `/api/benchmarks/history` and
  `/api/regime/history` return `503` when `DATABASE_URL` is unset. There are no
  credentials in config: all secrets live in Secret Manager.
