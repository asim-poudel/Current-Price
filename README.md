# Current Price

Current Price forecasts tomorrow's German day-ahead electricity prices before the auction closes. It combines recent SMARD market data, a frozen CNN-LSTM model, a FastAPI service, PostgreSQL storage, and a responsive Next.js dashboard. This guide explains the repository, the forecast pipeline, local setup, tests, and Vercel deployment.

For a deeper explanation of the system concepts and implementation, see the [comprehensive project guide](docs/project-guide.md). Version 2 (missing-data filling and the pre-auction schedule) is explained for beginners in [docs/v2updates.pdf](docs/v2updates.pdf).

## Live deployment

Website: [https://current-price-hhh.vercel.app](https://current-price-hhh.vercel.app)

## What the application shows

The dashboard presents the forecast for the next delivery day and the result of the previous forecast:

- A day-ahead price chart and hourly values in EUR/MWh for every hour of the delivery day
- When the forecast was issued, and which input hours were recovered from Energy-Charts or estimated
- Berlin and Coordinated Universal Time (UTC) delivery timestamps
- Predicted prices compared with the auction results
- Mean absolute error (MAE), root mean squared error (RMSE), symmetric mean absolute percentage error (sMAPE), guarded MAPE, and the worst forecast hour
- Project Q&A grounded in static model documentation and current evaluation data
- Backend, model, database, and forecast status

## How forecasting works

The EPEX day-ahead auction for tomorrow (day D+1) closes at 12:00 Berlin time today (day D). A forecast is only useful if it is made before that, so each run forecasts every hour of the next Berlin calendar day:

- **Forecast origin:** 00:00 Berlin on the delivery day (23:00 UTC in winter, 22:00 UTC in summer).
- **Runs:** Vercel Cron calls the job at 06:00, 07:00 and 08:00 UTC. The second and third calls retry a run that had to wait; a finished run is never repeated.
- **Deadline:** a run made after 12:00 Berlin on the day before delivery is recorded as `missed` instead of producing a forecast.

Each run:

1. Downloads 504 hours of price and load data from the newest five SMARD weekly files. The model uses the last 336 hours; the 168 hours before them are only used as references for gap filling.
2. Takes any price hour SMARD is missing from [Energy-Charts](https://energy-charts.info) (Fraunhofer ISE, CC BY 4.0), which republishes the same official auction prices.
3. Fills the remaining gaps with the version 2 rules in `backend/forecast/imputation.py`:
   - 3 hours or less, with real values on both sides: a straight line between them.
   - Longer: the average of the real values at the same hour 7 days earlier, 1 day earlier and 1 day later (only if still before the origin).
   - Actual load: the TSO's forecast load for the same hours times the recent actual/forecast ratio. The last ~17 hours of actual load are never published before the run, so this happens every day.
   - Prices in the 12 hours before the origin are never estimated by the long-gap rule, and there are limits on how many hours may be filled. If a rule cannot be met, the run stays `pending` and retries.
4. Stores every value with its source (`smard`, `energy_charts`, `filled_linear`, `filled_seasonal` or `filled_load_ratio`). A real value always replaces a filled one later; a filled value never replaces a real one.
5. Builds the 15 features in the frozen training order from the final 336 hours, applies the stored scaler, and runs ONNX Runtime with an input shape of `(1, 168, 15)`.
6. Reverses the target scaling and stores one prediction per delivery hour: 24 normally, 23 on the spring clock-change day, and 24 of the 25 hours on the autumn one.
7. Evaluates the previous delivery day against real auction prices only. Estimated prices are never used to score a forecast.

The SMARD series are:

| Data | Filter | Region |
| --- | --- | --- |
| Day-ahead price | `4169` | `DE-LU` |
| Actual grid load | `410` | `DE` |
| Forecast grid load | `411` | `DE` |

The model is frozen. Daily jobs run inference only and never retrain it.

## Application flow

The backend owns ingestion and inference. PostgreSQL connects the scheduled job to the public API and dashboard:

```text
SMARD API     Energy-Charts (backup prices)
   |               |
   v               v
FastAPI daily job -> gap filling -> 15 features -> scaler -> ONNX model
   |                                                     |
   +---------------- PostgreSQL <------------------------+
                         |
                         v
              Forecast, evaluation, and Q&A APIs
                         |
                         v
                  Next.js dashboard
```

The Q&A route handles current metric questions with deterministic code. Static and mixed questions use the bundled retrieval index and Gemini, with bounded transient retries and a stable fallback generation model using the same API key. The static index never stores dynamic evaluation values. While open, the dashboard refreshes its uncached server data every five minutes.

## Project structure

The repository separates deployable services from research and export artifacts:

| Path | Purpose |
| --- | --- |
| `backend/app.py` | FastAPI routes, error envelopes, CORS, and request validation |
| `backend/forecast/` | SMARD ingestion, feature engineering, ONNX inference, metrics, database access, jobs, and Q&A |
| `backend/assets/` | Deployable ONNX model, scaler parameters, smoke fixture, RAG index, and SHA-256 manifest |
| `backend/migrations/` | PostgreSQL schema, applied in name order by `backend/migrate.py` |
| `backend/tests/` | Backend contract, feature, job, metric, and API tests |
| `frontend/app/` | Next.js App Router entry point and global design system |
| `frontend/components/` | Dashboard, charts, forecast table, metrics, and Q&A components |
| `frontend/lib/` | Typed API client and public response types |
| `frontend/tests/` | Mock API and Playwright browser tests |
| `scripts/local-smoke.ps1` | Docker-backed frontend and backend integration check |
| `scripts/build_rag_index.py`, `scripts/refresh_manifest.py` | Rebuild the Q&A index and the asset checksums after documentation or configuration changes |
| `docs/v2updates.pdf` | Beginner-friendly explanation of version 2 |
| `scripts/export_model.py` | Controlled Keras-to-ONNX export and artifact refresh |
| `notebook/` | Data preparation, feature, model, evaluation, and RAG notebooks |
| `data/` | Archived SMARD source data and processed research data |
| `models/` | Original Keras model and training-time scalers |
| `rag_assets/` | Source RAG artifacts used by the export process |
| `results/` | Offline predictions and evaluation reports |
| `docs/` | Data dictionary and static RAG source material |
| `compose.yaml` | Local PostgreSQL 17 service |

## Prerequisites

Install these tools before starting:

- Python 3.12
- uv 0.11 or later
- Node.js 20.9 or later
- Docker Desktop with the Docker engine running
- PowerShell 7 or Windows PowerShell 5.1

Gemini is optional for local forecasting. Add a Gemini API key only when you need static or mixed Q&A answers.

## Configure local environment files

The `.env.example` files are templates. Applications do not read them directly. Copy each template to `.env.local` from the repository root:

```powershell
Copy-Item backend\.env.example backend\.env.local
Copy-Item frontend\.env.example frontend\.env.local
```

The local templates already contain the Docker database address, development-only job secret, rate-limit salt, and both supported frontend origins. Keep production secrets out of these files and out of the frontend.

Backend variables:

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | PostgreSQL connection string |
| `GEMINI_API_KEY` | Gemini access for static and mixed Q&A |
| `CRON_SECRET` | Bearer secret for scheduled and manual forecast jobs |
| `RATE_LIMIT_SALT` | Salt used to HMAC-hash client IP addresses |
| `ALLOWED_ORIGINS` | Comma-separated frontend origins without trailing slashes |

Frontend variable:

| Variable | Purpose |
| --- | --- |
| `NEXT_PUBLIC_API_BASE_URL` | Public FastAPI base URL, such as `http://localhost:8000` |

Restart a development server after changing its `.env.local` file.

## Run the project locally

Run each application in its own PowerShell terminal.

### 1. Start PostgreSQL

From the repository root:

```powershell
docker compose up -d --wait postgres
```

The development database listens on port `5432` and stores its data in the `currentprice_postgres` Docker volume.

### 2. Install and migrate the backend

From the repository root:

```powershell
cd backend
uv run --env-file .env.local --with-requirements requirements.txt --python 3.12 python migrate.py
```

The migration is idempotent. It creates tables for observations, forecast runs, forecast points, evaluations, and Q&A rate limits. It does not insert historical fixtures into operational data.

### 3. Start FastAPI

From `backend/`:

```powershell
uv run --env-file .env.local --with-requirements requirements.txt --python 3.12 uvicorn app:app --reload --host 127.0.0.1 --port 8000
```

Check the service at `http://127.0.0.1:8000/api/health`. The response should report `ok` for both the model and database.

### 4. Install and start Next.js

Open another PowerShell terminal:

```powershell
cd frontend
npm ci
npm run dev
```

Open `http://localhost:3000`. The dashboard should show `Live` or `Awaiting first forecast`. If it shows `Backend API not configured`, confirm that `frontend/.env.local` exists, then restart Next.js.

### 5. Create the first forecast

The dashboard has no live forecast until the daily job completes. Call the authenticated endpoint with the development secret:

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri http://localhost:8000/api/jobs/daily-forecast `
  -Headers @{ Authorization = "Bearer local-dev-secret" }
```

A `pending` response means a required hour could not be recovered or filled within the rules; the message says which. A `missed` response means it is already past 12:00 Berlin, when tomorrow's auction closed. Database, model, authentication, and application failures return an error instead.

To try the whole pipeline at any time of day without writing anything to the database, add `?dry_run=true`:

```powershell
Invoke-RestMethod `
  -Method Post `
  -Uri "http://localhost:8000/api/jobs/daily-forecast?dry_run=true" `
  -Headers @{ Authorization = "Bearer local-dev-secret" }
```

The response lists the forecast and exactly which input hours were recovered or estimated.

## Verify the project

Run unit, production-build, browser, and integration checks before deployment.

Run backend tests from `backend/`:

```powershell
uv run --with-requirements requirements-dev.txt --python 3.12 python -m pytest
```

`tests/test_db_integration.py` also runs the migrations and database queries against a real PostgreSQL when `TEST_DATABASE_URL` points to a disposable database. It deletes all tables, so never point it at production:

```powershell
$env:TEST_DATABASE_URL = "postgresql://currentprice:currentprice_dev@localhost:5432/currentprice_test"
uv run --with-requirements requirements-dev.txt --python 3.12 python -m pytest tests/test_db_integration.py
```

Run frontend checks from `frontend/`:

```powershell
npm run lint
npm run build
npx playwright install chromium
npm run test:e2e
```

Run the real Docker-backed integration check from the repository root:

```powershell
.\scripts\local-smoke.ps1
```

The smoke script uses ports `18000` and `13000`. Add `-RunForecast` to include a live SMARD request and forecast attempt:

```powershell
.\scripts\local-smoke.ps1 -RunForecast
```

## API endpoints

Every public JSON response uses `schema_version: "1.0"`.

| Method | Endpoint | Purpose | Authentication |
| --- | --- | --- | --- |
| `GET` | `/api/health` | Model, database, and latest job health | None |
| `GET` | `/api/forecast/current` | Latest completed 24-hour forecast | None |
| `GET` | `/api/evaluation/latest` | Latest evaluation metrics | None |
| `GET` | `/api/evaluation/latest/series` | Predicted and observed hourly series | None |
| `POST` | `/api/rag/ask` | Static, dynamic, or mixed project Q&A | Rate limited |
| `GET` | `/api/jobs/daily-forecast` | Vercel Cron execution | Bearer secret |
| `POST` | `/api/jobs/daily-forecast` | Manual retry; add `?dry_run=true` to run every step without saving | Bearer secret |

UTC is the canonical storage timezone. API rows also include Berlin display time, timezone abbreviation, and UTC offset.

## Deploy to Vercel

Create two Vercel projects from the same repository.

### Deploy the backend

Configure the backend project:

- Root Directory: `backend`
- Framework Preset: FastAPI
- Region: Frankfurt (`fra1`)
- Environment variables: `DATABASE_URL`, `GEMINI_API_KEY`, `CRON_SECRET`, `RATE_LIMIT_SALT`, and `ALLOWED_ORIGINS`

Create a Neon PostgreSQL database and run `backend/migrate.py` against its connection string before the first forecast, and again before deploying a version that adds a migration. Each migration only adds to the schema and can be run more than once. The backend cron calls the job at `0 6`, `0 7` and `0 8` UTC; each run forecasts the next Berlin day and must finish before 12:00 Berlin.

### Deploy the frontend

Configure the frontend project:

- Root Directory: `frontend`
- Framework Preset: Next.js
- Environment variable: `NEXT_PUBLIC_API_BASE_URL=https://your_backend_project.vercel.app`

Add the deployed frontend origin to the backend's `ALLOWED_ORIGINS`, then redeploy the backend configuration. Never expose database, Gemini, cron, or rate-limit secrets through a `NEXT_PUBLIC_` variable.

## Rebuild frozen model assets

Normal development and deployment use the committed ONNX bundle. Rebuild it only when the frozen production artifacts intentionally change.

Create an isolated environment and run the exporter from the repository root:

```powershell
py -3.12 -m venv scripts\.venv
scripts\.venv\Scripts\python.exe -m pip install -r scripts\requirements-convert.txt
scripts\.venv\Scripts\python.exe -m pip install --no-deps tf2onnx==1.16.1
scripts\.venv\Scripts\python.exe scripts\export_model.py
```

The exporter produces the opset 18 ONNX model, verifies Keras parity, refreshes scaler parameters and smoke data, copies RAG assets, and updates SHA-256 hashes.

After editing `models/cnn_lstm_config.json` or `docs/rag_sources/static_model_evaluation.md`, copy the config to `backend/assets/`, rebuild the Q&A index and refresh the hashes (no TensorFlow needed; only changed sections are re-embedded, which needs `GEMINI_API_KEY`):

```powershell
python scripts\build_rag_index.py
python scripts\refresh_manifest.py
```

The backend refuses to run when any asset differs from its recorded hash. Keep the JSON and text assets with LF line endings so the committed bytes match the hashes.

## Troubleshooting local setup

Use the backend health response and the dashboard notice to identify the failing layer:

| Problem | Check |
| --- | --- |
| `Backend API not configured` | Create `frontend/.env.local`, set `NEXT_PUBLIC_API_BASE_URL`, and restart Next.js |
| `Backend unavailable` | Confirm FastAPI is listening on port `8000` and open `/api/health` |
| `Database unavailable` | Start Docker, run `docker compose up -d --wait postgres`, and apply the migration |
| Browser reports a CORS failure | Add the exact frontend origin to `ALLOWED_ORIGINS` without a trailing slash |
| Dashboard has no forecast | Run the manual job and inspect its `complete`, `pending`, `missed`, or error response |
| Dashboard shows `Data pending` | The latest run is waiting; `/api/health` shows its `error_code` (`fill_not_allowed` or `source_incomplete`). It retries at the next scheduled hour |
| Dashboard shows `Forecast missed` | No run completed before 12:00 Berlin; check the Vercel cron logs for that morning |
| Static Q&A fails | Set `GEMINI_API_KEY`; metric-only questions do not require Gemini |

Stop the local database without deleting its data:

```powershell
docker compose down
```

To erase the local database volume and start from an empty database, run `docker compose down -v`. This deletion cannot be reversed.
