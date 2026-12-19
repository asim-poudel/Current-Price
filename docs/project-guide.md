# Current Price: Project Guide

This guide explains the ideas behind the project and follows the code through a normal forecast run. It covers the live application, the model and its inputs, storage, evaluation, project Q&A, the dashboard, and the research notebooks. For copy-and-paste setup and deployment commands, use the repository [README](../README.md).

## 1. What this project does

Current Price predicts Germany/Luxembourg (`DE-LU`) day-ahead electricity prices for every hour of the next Berlin delivery day, before the EPEX auction for that day closes at 12:00 Berlin time. A backend job runs each morning, obtains recent prices and German grid-load series from SMARD, recovers missing prices from Energy-Charts, fills any remaining gaps with documented rules, transforms the data, and runs a frozen CNN-LSTM model. It saves the prediction and source observations in PostgreSQL. A later run compares the previous forecast with realized prices and records its error metrics. A Next.js dashboard displays the latest forecast and evaluation.

The system also answers questions about the model and its performance. Some answers come directly from structured live evaluation data; explanatory answers use a prebuilt static document index and Gemini. The production forecast job does not use Gemini and does not train the model.

## 2. Architecture at a glance

```mermaid
flowchart LR
    S[SMARD hourly series] --> J[FastAPI daily job]
    E[Energy-Charts backup prices] --> J
    J --> G[Gap filling with source tags]
    G --> V[Validation and feature building]
    V --> X[Saved scalers and ONNX model]
    X --> DB[(PostgreSQL)]
    DB --> API[Forecast, evaluation, health, and Q&A API]
    API --> UI[Next.js dashboard]
    API --> Q[Project Q&A]
    Q -->|static or explanatory question| R[Saved retrieval index and Gemini]
    Q -->|supported live metric question| DB
```

The backend is under [`backend/`](../backend/). Its HTTP routes are in [`backend/app.py`](../backend/app.py); the forecasting, data, model, database, and Q&A implementation is in [`backend/forecast/`](../backend/forecast/). The frontend lives in [`frontend/`](../frontend/). Model research and historical evaluation are in [`notebook/`](../notebook/), while [`data/`](../data/), [`models/`](../models/), and [`results/`](../results/) hold research inputs, the original training artifacts, and offline outputs.

## 3. Terms used in the code

| Term | Meaning in this project |
|---|---|
| Forecast origin | The first hour being forecast: 00:00 Berlin on the delivery day (23:00 UTC in winter, 22:00 UTC in summer). The forecast is issued earlier, between 06:00 and 08:00 UTC the day before. |
| Delivery day | The Berlin calendar day whose prices are forecast (D+1). It has 24 hours, except 23 on the spring clock change and 25 on the autumn one. |
| Gate closure | 12:00 Berlin on the day before delivery, when the EPEX day-ahead auction stops taking bids. A forecast made after it is recorded as `missed`. |
| Filled value | An input hour SMARD did not publish, estimated by the version 2 gap-filling rules and stored with a `filled_*` source tag. |
| Horizon | The numbered delivery hour in the forecast, from 1 through 24 (23 on the spring clock-change day). Horizon 1 is the origin timestamp. |
| Lookback | The 168 hourly feature rows supplied to the model immediately before the forecast origin. |
| Raw history | The 336 source observations needed to form those 168 feature rows, including the earlier price history used for lags and rolling statistics. The job downloads 504 hours so the gap-filling rules can look 7 days further back. |
| Observation | One UTC hourly timestamp with a day-ahead price, actual load, and forecast load. |
| Frozen model | The committed production model and scalers. Daily operation runs inference only; it does not fit or update model parameters. |

All stored and exchanged timestamps are timezone-aware UTC. The API also provides `Europe/Berlin` display timestamps and an offset/zone label. UTC keeps the timeline continuous through daylight-saving changes; Berlin time is for people reading the dashboard.

## 4. Daily forecast, from schedule to database

### 4.1 Choosing the run and its origin

Vercel calls `GET /api/jobs/daily-forecast` at `0 6`, `0 7` and `0 8` UTC. The route also accepts `POST` for a manual run. Both require `Authorization: Bearer <CRON_SECRET>`. [`delivery_plan`](../backend/forecast/schedule.py) takes the current Berlin date D and plans the forecast for D+1: the origin is 00:00 Berlin on D+1, the deadline (gate closure) is 12:00 Berlin on D, and the number of delivery hours is 23, 24 or 25.

Before fetching data, the job validates the committed artifact hashes, marks any earlier run whose deadline has passed while it was still `pending` as `missed`, and tries to claim a unique database row for the origin. This makes retries safe:

- A completed origin returns `complete` with `idempotent: true` and skips another download.
- A recent `running` origin is treated as already in progress and returns HTTP 409.
- A pending, failed or missed run, or a `running` run older than 15 minutes, can be claimed again.
- If the deadline has already passed, the run is marked `missed` and nothing is forecast.
- If the input window cannot be completed within the fill rules, the run is marked `pending` (error code `fill_not_allowed` or `source_incomplete`) and returns HTTP 202. The next scheduled call retries it.
- Other failures mark the run `failed` and are raised to the API layer.

Run state is recorded in `forecast_runs`; the state values are constrained by the SQL migrations to `running`, `pending`, `complete`, `failed`, or `missed`. `?dry_run=true` runs every step except the database writes, at any time of day.

### 4.2 Download, recover and fill the input data

[`backend/forecast/smard.py`](../backend/forecast/smard.py) fetches three hourly series:

| Series | SMARD filter | Region | Stored field |
|---|---:|---|---|
| Day-ahead price | `4169` | `DE-LU` | `price_eur_mwh` |
| Actual grid load | `410` | `DE` | `load_actual_mwh` |
| Forecast grid load | `411` | `DE` | `load_forecast_mwh` |

For each series, the client reads the hourly index and requests its newest five weekly data files. HTTP/URL, timeout, malformed JSON, and SMARD response errors are retried up to three attempts with short exponential delays. A null series value means the hour is missing; a non-finite value or two conflicting values for one timestamp is an error.

[`backend/forecast/inputs.py`](../backend/forecast/inputs.py) then completes the 504-hour window ending one hour before the origin:

1. Missing price hours are requested from [Energy-Charts](https://energy-charts.info) ([`energy_charts.py`](../backend/forecast/energy_charts.py)), which republishes the official auction prices. Quarter-hour prices are averaged to the hour only when all four are present. These are real values.
2. Remaining gaps are filled by [`imputation.py`](../backend/forecast/imputation.py): gaps of 3 hours or less with straight-line interpolation; longer gaps with the average of the real values at the same hour 7 days earlier, 1 day earlier and 1 day later (only if before the origin); actual load from forecast load times the median actual/forecast ratio of the last 168 real hours. Price gaps that reach the origin, or long ones ending less than 12 hours before it, are never estimated. At most 72 price hours and 96 load hours may be filled, and a filled price must lie within the window's real price range plus 10%.
3. The last 336 hours are stored in `hourly_observations` with a source tag per value. A real value replaces a stored filled value; a filled value never replaces a real one.

The version 2 rules, the tests that chose them and their limits are explained step by step for beginners in [`docs/v2updates.pdf`](v2updates.pdf).

### 4.3 Build the 15 model inputs

[`build_feature_matrix`](../backend/forecast/features.py) checks the 336 rows for timezone-aware UTC timestamps, exact one-hour spacing, and finite values. It uses the first 168 prices as warm-up history and creates one feature row for each of the final 168 hours. The input columns and their frozen order are:

| # | Feature | What it represents |
|---:|---|---|
| 1 | `load_actual_mwh` | Observed German load at that historical input hour |
| 2 | `load_forecast_mwh` | Forecast German load at that historical input hour |
| 3-4 | `hour_sin`, `hour_cos` | Cyclic encoding of the hour in Berlin local time |
| 5-6 | `dow_sin`, `dow_cos` | Cyclic encoding of weekday in Berlin local time |
| 7 | `weekend` | 1 for Saturday or Sunday in Berlin time, otherwise 0 |
| 8-11 | `price_lag_1`, `price_lag_24`, `price_lag_48`, `price_lag_168` | Earlier prices 1 hour, 1 day, 2 days, and 1 week before the input timestamp |
| 12-15 | `price_roll_mean_24`, `price_roll_std_24`, `price_roll_mean_168`, `price_roll_std_168` | Mean and sample standard deviation of the preceding 24 and 168 prices |

Each rolling window ends before the row's current price, so the features contain no current or future target value. The feature order is checked against the scaler metadata to prevent accidentally feeding the model a reordered matrix. Although the system fetches three complete days of hourly history, the model consumes only the final 168 rows after the earlier prices have supplied feature history.

The 15 columns are standardized with the saved training-time `StandardScaler` values in `backend/assets/scaler_parameters.json`. The resulting model input has shape `(168, 15)`; inference adds a batch dimension to produce `(1, 168, 15)`.

### 4.4 Run the frozen model and store its output

[`backend/forecast/inference.py`](../backend/forecast/inference.py) loads the ONNX model with ONNX Runtime's CPU provider and caches the session. It checks that the scaled input is finite and has shape `(168, 15)`. The model must return 24 finite scaled values. The code reverses the saved target `RobustScaler` transformation, yielding EUR/MWh values.

The model is the CNN-LSTM `cnn_lstm_v1_frozen`: two causal 1D convolution layers (32 filters and kernel size 3 each), max pooling by 2, an LSTM with 64 units, a 64-unit dense layer, dropout, and a final dense layer with 24 outputs. The trained Keras model is kept in `models/`; production uses `backend/assets/best_cnn_lstm.onnx`. Daily jobs never load the training framework or retrain the model.

The results are saved as `forecast_points`, one per delivery hour starting at the origin: 24 normally, 23 on the spring clock-change day (the model's 24th value belongs to the next day), and 24 of 25 on the autumn one (the last hour is not forecast). The forecast row is marked `complete` in the same transaction as its points, together with the counts of recovered and filled hours and a JSON summary of every filled stretch.

## 5. Evaluating the previous forecast

After fetching and saving the current observations, the job finds the most recent completed forecast with an origin earlier than the current one. With the pre-auction schedule this is the forecast for day D, whose auction prices are already published. It joins that forecast's delivery timestamps to observed prices in `hourly_observations`, using only real prices (`smard` or `energy_charts`); an estimated price never counts as an actual.

If fewer real prices exist than forecast hours, the evaluation is `pending`, records `available_actual_hours`, and leaves the metrics empty. The next successful daily run can update it. With all 24 actuals, [`backend/forecast/metrics.py`](../backend/forecast/metrics.py) calculates:

- **MAE**: average absolute error, in EUR/MWh.
- **RMSE**: square root of the average squared error, in EUR/MWh.
- **sMAPE**: symmetric percentage error, in percent.
- **Guarded MAPE**: average absolute percentage error only where `abs(actual) >= 1.0 EUR/MWh`. Smaller-magnitude actual prices are excluded and counted, because a near-zero denominator makes MAPE unstable.
- **Worst hour**: the delivery timestamp with the largest absolute error and its actual, predicted, and error values.

The threshold and excluded-hour count are returned with the evaluation so the dashboard and API consumers can interpret guarded MAPE. The completed metrics are stored in `forecast_evaluations`. This is operational evaluation of the previous run; it is different from the static offline research tables in `results/`.

## 6. Database model

The schema is defined in [`backend/migrations/001_init.sql`](../backend/migrations/001_init.sql) and extended by [`002_gap_fill_and_delivery_schedule.sql`](../backend/migrations/002_gap_fill_and_delivery_schedule.sql). [`backend/migrate.py`](../backend/migrate.py) applies every migration in name order; each one can safely run more than once, and 002 only adds columns and widens checks, so the version 1 backend keeps working after it.

| Table | Purpose | Key relationship |
|---|---|---|
| `hourly_observations` | Price and load values keyed by UTC hour, each with a source tag (`smard`, `energy_charts` or a `filled_*` method) | One row per timestamp |
| `forecast_runs` | Origin, delivery date, gate closure, model/version hash, input interval, status, filled/recovered hour counts, input-quality JSON, and run timestamps | One unique run per forecast origin |
| `forecast_points` | The 23 or 24 predicted values for a run | Run + horizon is the primary key |
| `forecast_evaluations` | Pending/completed evaluation, available and expected actual hours, metric values, and worst hour | One evaluation per forecast run |
| `rag_rate_limits` | Per-client Q&A request counts by minute | Hashed client key + UTC minute |

Database access is centralized in [`backend/forecast/db.py`](../backend/forecast/db.py). Connections use `DATABASE_URL`; missing configuration or connection failures are converted into a sanitized 503 response. Each database helper commits its own transaction, so successfully fetched observations can remain stored even if a later model stage fails.

## 7. HTTP API

Every project JSON response includes `schema_version: "1.0"`. Public routes are implemented in [`backend/app.py`](../backend/app.py).

| Method and route | Purpose | Access |
|---|---|---|
| `GET /api/health` | Reports model asset and database checks plus the latest run, its delivery date and error code | Public |
| `GET /api/forecast/current` | Returns the newest completed forecast, its delivery date, gate closure, whether it was issued in time, input quality, and hourly rows | Public |
| `GET /api/evaluation/latest` | Returns pending/completed status, metrics, and worst hour | Public |
| `GET /api/evaluation/latest/series` | Returns the prior forecast's hourly prediction/actual comparison | Public |
| `POST /api/rag/ask` | Answers an in-scope project question | Public, limited to 10 requests per client per minute |
| `GET` or `POST /api/jobs/daily-forecast` | Runs or retries the daily forecasting job; `?dry_run=true` runs it without saving | Requires the cron bearer secret |

The API adds Berlin local timestamps and timezone labels to forecast and series rows while keeping UTC fields as the canonical values. Standard errors use an envelope with `schema_version` and an `error` object. An unavailable database produces HTTP 503; missing forecasts/evaluations produce HTTP 404; invalid requests produce HTTP 422; an already-running origin produces HTTP 409; and excess Q&A requests produce HTTP 429.

`/api/health` can return HTTP 200 while reporting `status: "degraded"`; inspect `checks.model` and `checks.database` to see which dependency failed. The health route checks asset hashes but does not run a new prediction.

## 8. Project Q&A: live facts and static documents

Q&A starts by validating a question of 1-500 characters, hashing the first forwarded client IP with `RATE_LIMIT_SALT`, and incrementing a UTC-minute counter in the database. The counter is limited to 10 requests per client per minute; old counters are pruned after one day.

[`backend/forecast/rag.py`](../backend/forecast/rag.py) routes questions using project-scope terms and phrases:

1. **Unsupported** questions are refused without retrieval.
2. **Dynamic** questions ask about phrases such as “latest forecast” or “yesterday.” If the question asks for MAE, RMSE, sMAPE, guarded MAPE, or the worst hour, Python formats the answer from database metrics directly. Gemini does not calculate those numbers.
3. **Static** questions ask about architecture, features, training, definitions, and historical results. The API embeds the query, ranks the bundled static chunks by a weighted semantic/word-overlap score, and keeps up to four chunks above the configured threshold.
4. **Mixed** questions combine live and explanatory language. The response can include both retrieved static passages and the current operational evaluation record.

Static embeddings and chunks are prebuilt in `backend/assets/rag/`; the source assets are in `rag_assets/`. Live evaluation is fetched from PostgreSQL for the request and is deliberately not part of the static embedding index. Static retrieval and Gemini-backed answers need `GEMINI_API_KEY`; forecast generation and deterministic dynamic metric answers do not.

Gemini receives only the selected evidence, a structured answer schema, and grounding rules. The backend checks that returned source IDs came from the supplied evidence and blocks unsupported numeric claims. A configured primary generation model has a fallback model for selected transient/API failures. A lack of evidence results in a refusal rather than a guessed answer. These checks reduce unsupported output, but the route classification is a small set of phrase/term rules, not a general-purpose intent classifier.

## 9. Frontend behavior

The app is a Next.js App Router site. [`frontend/app/page.tsx`](../frontend/app/page.tsx) renders the page dynamically and gets health, forecast, evaluation, and comparison data from the API in parallel. The API client sets `cache: "no-store"`. [`AutoRefresh.tsx`](../frontend/components/AutoRefresh.tsx) asks the router to refresh server data every five minutes while the page is open.

[`Dashboard.tsx`](../frontend/components/Dashboard.tsx) presents the service state, the forecast for the delivery day with a note on when it was issued and which inputs were recovered or estimated, a full hourly table, previous-run comparison, and metric cards. It labels a waiting run `Data pending` and a run that passed the auction deadline `Forecast missed`, and credits Energy-Charts in the footer when its prices were used. The chart and table show Berlin and UTC times; negative prices remain visible. The grounded Q&A form calls the backend API directly. Its availability depends on the backend health response, and API errors are displayed in the interface.

The frontend only receives `NEXT_PUBLIC_API_BASE_URL`. Database credentials, Gemini keys, cron secrets, and the Q&A rate-limit salt are backend-only configuration and must not be exposed through a `NEXT_PUBLIC_` variable.

## 10. Research and model-development notebooks

The seven notebooks document how the committed model and static evaluation were produced. They are an offline workflow; they are not called by the live daily job.

| Notebook | Role |
|---|---|
| `01-smard-cleaning.ipynb` | Reads the archived SMARD CSVs, parses German local timestamps through daylight-saving changes, converts to UTC, aligns price and load series, and writes the cleaned Parquet dataset. |
| `02-features.ipynb` | Builds calendar, past-price lag, and rolling features; records validity flags; checks leakage-safe 168-row inputs and the 336-hour minimum history. |
| `03-baselines.ipynb` | Creates daily/weekly naive baselines, constructs 168-hour/24-hour windows, and defines chronological train/validation/test splits (70%/15%/15% of the windows). |
| `04-lstm.ipynb` | Trains and evaluates a plain LSTM baseline with training-only scaling and validation-based checkpoint/learning-rate callbacks. |
| `05-cnn-lstm.ipynb` | Trains the CNN-LSTM candidate, compares it with the LSTM, and exports model configuration and the frozen Keras artifact. |
| `06-evaluation.ipynb` | Compares predictions on common test origins, computes horizon/time/subset analyses, and writes historical evaluation artifacts and static Q&A source material. |
| `07-rag-assistant.ipynb` | Builds and validates the static retrieval index and tests the separation between permanent model facts and live database facts. |

The raw source exports are under `data/raw/smard/`, processed Parquet files under `data/processed/`, original Keras/scaler files under `models/`, and offline metrics/predictions under `results/`. `docs/rag_sources/static_model_evaluation.md` contains historical—not live—results. Use its period labels when interpreting those values; the latest operational metrics come from PostgreSQL.

The production assets are built by [`scripts/export_model.py`](../scripts/export_model.py). It exports Keras to ONNX opset 18, checks Keras/ONNX scaled-output parity and price parity, serializes the training scaler parameters, refreshes a smoke fixture and a feature-parity fixture, copies RAG files, and writes SHA-256 hashes to `backend/assets/production_manifest.json`. At runtime, `verify_assets()` checks those hashes before the daily job claims a run. Rebuild this bundle only when intentionally changing the frozen model or its supporting data/assets; ordinary runs use the committed ONNX bundle.

## 11. Configuration and local operation

The example environment files are [`backend/.env.example`](../backend/.env.example) and [`frontend/.env.example`](../frontend/.env.example). The backend needs `DATABASE_URL`, `CRON_SECRET`, and `RATE_LIMIT_SALT`; `ALLOWED_ORIGINS` controls CORS. `GEMINI_API_KEY` is optional unless using Gemini-backed Q&A. The frontend needs `NEXT_PUBLIC_API_BASE_URL` to reach FastAPI.

For PostgreSQL, migrations, FastAPI, Next.js, tests, the integration smoke script, and two-project Vercel deployment steps, follow the [README's operations guide](../README.md). Locally, [`compose.yaml`](../compose.yaml) starts PostgreSQL 17 and persists its data in a named Docker volume. The README also documents the destructive `docker compose down -v` option; use it only when you intend to erase that local database volume.

## 12. Existing checks and what they protect

The backend tests under `backend/tests/` cover feature parity against the notebook fixture, ONNX output against a fixed smoke fixture, malformed/non-finite inputs, metric edge cases, Berlin daylight-saving display, the delivery-day schedule and deadline, every gap-filling rule, Energy-Charts parsing, the job's complete/pending/missed/dry-run paths, a real-data regression check that filled gaps barely move the forecast, API error/CORS contracts and new fields, and Q&A routing/retry behavior. `test_db_integration.py` runs the migrations and queries against a disposable PostgreSQL when `TEST_DATABASE_URL` is set. Frontend browser tests cover dashboard behavior through a mock API. The README lists how to run these checks. This guide describes the implemented checks; it does not imply that they were run as part of writing this document.

## 13. Where to look next

- To start or deploy the app, follow [`README.md`](../README.md).
- To understand the forecast lifecycle, start at [`backend/forecast/jobs.py`](../backend/forecast/jobs.py), then read `schedule.py`, `inputs.py`, `imputation.py`, `smard.py`, `energy_charts.py`, `features.py`, `inference.py`, and `db.py`.
- To inspect the HTTP contract, read [`backend/app.py`](../backend/app.py) and [`frontend/lib/types.ts`](../frontend/lib/types.ts).
- To understand the research dataset and feature definitions, read [`docs/data_dictionary.md`](data_dictionary.md), notebooks 01-03, and [`models/cnn_lstm_config.json`](../models/cnn_lstm_config.json).
- To inspect production model parity and asset integrity, read [`scripts/export_model.py`](../scripts/export_model.py), `backend/assets/production_manifest.json`, and `backend/tests/test_contract.py`.
- To distinguish static historical evaluation from current production performance, read [`docs/rag_sources/static_model_evaluation.md`](rag_sources/static_model_evaluation.md) alongside the live evaluation API behavior above.
