-- Version 2: gap filling with provenance flags and the pre-auction schedule.
-- Safe to run more than once. Only adds columns, widens checks and keeps all
-- existing rows valid, so the previous backend keeps working after it runs.

-- 1. Where each stored value came from.
--    smard / energy_charts = real data; filled_* = estimated by the fill rules.
ALTER TABLE hourly_observations
    ADD COLUMN IF NOT EXISTS price_source TEXT NOT NULL DEFAULT 'smard',
    ADD COLUMN IF NOT EXISTS load_actual_source TEXT NOT NULL DEFAULT 'smard',
    ADD COLUMN IF NOT EXISTS load_forecast_source TEXT NOT NULL DEFAULT 'smard';

ALTER TABLE hourly_observations DROP CONSTRAINT IF EXISTS hourly_observations_price_source_check;
ALTER TABLE hourly_observations ADD CONSTRAINT hourly_observations_price_source_check
    CHECK (price_source IN ('smard', 'energy_charts', 'filled_linear', 'filled_seasonal'));

ALTER TABLE hourly_observations DROP CONSTRAINT IF EXISTS hourly_observations_load_actual_source_check;
ALTER TABLE hourly_observations ADD CONSTRAINT hourly_observations_load_actual_source_check
    CHECK (load_actual_source IN ('smard', 'filled_linear', 'filled_seasonal', 'filled_load_ratio'));

ALTER TABLE hourly_observations DROP CONSTRAINT IF EXISTS hourly_observations_load_forecast_source_check;
ALTER TABLE hourly_observations ADD CONSTRAINT hourly_observations_load_forecast_source_check
    CHECK (load_forecast_source IN ('smard', 'filled_linear', 'filled_seasonal'));

-- 2. Delivery-day schedule and input quality for each forecast run.
ALTER TABLE forecast_runs
    ADD COLUMN IF NOT EXISTS delivery_date DATE,
    ADD COLUMN IF NOT EXISTS gate_closure_utc TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS delivery_hours SMALLINT,
    ADD COLUMN IF NOT EXISTS filled_price_hours SMALLINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS filled_load_actual_hours SMALLINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS filled_load_forecast_hours SMALLINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS recovered_price_hours SMALLINT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS input_quality JSONB;

ALTER TABLE forecast_runs DROP CONSTRAINT IF EXISTS forecast_runs_delivery_hours_check;
ALTER TABLE forecast_runs ADD CONSTRAINT forecast_runs_delivery_hours_check
    CHECK (delivery_hours IS NULL OR delivery_hours BETWEEN 23 AND 25);

-- "missed": the auction closed before a forecast could be made.
ALTER TABLE forecast_runs DROP CONSTRAINT IF EXISTS forecast_runs_status_check;
ALTER TABLE forecast_runs ADD CONSTRAINT forecast_runs_status_check
    CHECK (status IN ('running', 'pending', 'complete', 'failed', 'missed'));

CREATE INDEX IF NOT EXISTS forecast_runs_gate_closure_idx
    ON forecast_runs (gate_closure_utc)
    WHERE status IN ('pending', 'running');

-- 3. Evaluations of 23-hour days need 23 actual prices, not 24.
ALTER TABLE forecast_evaluations
    ADD COLUMN IF NOT EXISTS expected_actual_hours SMALLINT NOT NULL DEFAULT 24;

ALTER TABLE forecast_evaluations DROP CONSTRAINT IF EXISTS forecast_evaluations_expected_actual_hours_check;
ALTER TABLE forecast_evaluations ADD CONSTRAINT forecast_evaluations_expected_actual_hours_check
    CHECK (expected_actual_hours BETWEEN 1 AND 24);
