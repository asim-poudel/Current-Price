from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np

from . import db
from .config import MODEL_CONFIG_PATH, SCALER_PATH, read_json
from .features import build_feature_matrix, scale_features
from .imputation import FillNotAllowed, FillPolicy
from .inference import predict, verify_assets
from .inputs import PreparedInputs, prepare_inputs
from .metrics import evaluate
from .schedule import DeliveryPlan, delivery_plan
from .smard import SourceDataIncomplete
from .timeutils import UTC, as_utc, iso_utc


MODEL_HORIZON = 24


class JobInProgress(RuntimeError):
    pass


def canonical_origin(now: datetime | None = None) -> datetime:
    """Forecast origin for a run at ``now``: 00:00 Berlin on the next day."""
    return delivery_plan(now or datetime.now(UTC)).origin_utc


def evaluate_previous(origin_utc: datetime) -> None:
    run, rows = db.previous_forecast_rows(origin_utc)
    if not run or not rows:
        return
    expected = len(rows)
    # The query only returns real prices (SMARD or Energy-Charts); a filled
    # price is never used to judge a forecast.
    available = sum(row["actual_price_eur_mwh"] is not None for row in rows)
    metrics = None
    if available == expected:
        metrics = evaluate(
            [row["actual_price_eur_mwh"] for row in rows],
            [row["predicted_price_eur_mwh"] for row in rows],
            [iso_utc(row["delivery_time_utc"]) for row in rows],
        )
        metrics["worst_hour"]["delivery_time_utc"] = rows[
            max(
                range(expected),
                key=lambda index: abs(
                    rows[index]["predicted_price_eur_mwh"] - rows[index]["actual_price_eur_mwh"]
                ),
            )
        ]["delivery_time_utc"]
    db.upsert_evaluation(run["id"], available, expected, metrics)


def forecast_points(plan: DeliveryPlan, prediction: np.ndarray) -> list[dict]:
    """One point per delivery hour the model covers.

    The model always returns 24 hourly values starting at the origin. On the
    23-hour spring clock-change day the 24th value belongs to the next day and
    is dropped; on the 25-hour autumn day the last delivery hour has no value.
    """
    count = min(plan.delivery_hours, MODEL_HORIZON, len(prediction))
    return [
        {
            "horizon": horizon + 1,
            "delivery_time_utc": plan.origin_utc + timedelta(hours=horizon),
            "predicted_price_eur_mwh": float(prediction[horizon]),
        }
        for horizon in range(count)
    ]


def _quality_summary(prepared: PreparedInputs, plan: DeliveryPlan, points: list[dict]) -> dict:
    quality = dict(prepared.quality)
    quality["delivery_hours"] = plan.delivery_hours
    quality["forecast_hours"] = len(points)
    quality["unforecast_delivery_hours"] = plan.delivery_hours - len(points)
    return quality


def _predict(prepared: PreparedInputs, scaler: dict) -> np.ndarray:
    return predict(scale_features(build_feature_matrix(prepared.observations), scaler))


def run_daily_forecast(now: datetime | None = None, *, dry_run: bool = False) -> dict:
    now = as_utc(now or datetime.now(UTC))
    plan = delivery_plan(now)
    manifest = verify_assets()
    config = read_json(MODEL_CONFIG_PATH)
    scaler = read_json(SCALER_PATH)
    policy = FillPolicy.from_config(config)
    base = {
        "schema_version": "1.0",
        "forecast_origin_utc": iso_utc(plan.origin_utc),
        "delivery_date": plan.delivery_date.isoformat(),
        "gate_closure_utc": iso_utc(plan.gate_closure_utc),
    }

    if dry_run:
        # Runs every step except the database writes, at any time of day.
        try:
            prepared = prepare_inputs(plan.origin_utc, policy)
        except (SourceDataIncomplete, FillNotAllowed) as error:
            return {**base, "status": "pending", "dry_run": True, "message": str(error)}
        points = forecast_points(plan, _predict(prepared, scaler))
        return {
            **base,
            "status": "dry_run",
            "dry_run": True,
            "forecast_points": len(points),
            "predicted_price_eur_mwh": [round(point["predicted_price_eur_mwh"], 2) for point in points],
            "input_quality": _quality_summary(prepared, plan, points),
        }

    db.mark_overdue_runs_missed(now)
    run_id, state = db.claim_run(
        plan.origin_utc,
        config["model_version"],
        manifest["artifacts_sha256"]["best_cnn_lstm.onnx"],
        plan.origin_utc - timedelta(hours=168),
        plan.origin_utc - timedelta(hours=1),
        delivery_date=plan.delivery_date,
        gate_closure_utc=plan.gate_closure_utc,
        delivery_hours=plan.delivery_hours,
    )
    if state == "complete":
        return {**base, "status": "complete", "idempotent": True}
    if state == "running":
        raise JobInProgress("A forecast job for this origin is already running.")

    if now >= plan.gate_closure_utc:
        message = (
            f"The day-ahead auction for {plan.delivery_date.isoformat()} closed at "
            f"{iso_utc(plan.gate_closure_utc)}; a forecast made now would not be a forecast."
        )
        db.mark_run(run_id, "missed", "after_gate_closure", message)
        return {**base, "status": "missed", "message": message}

    try:
        prepared = prepare_inputs(plan.origin_utc, policy)
        db.upsert_observations(prepared.storage_rows)
        evaluate_previous(plan.origin_utc)
        points = forecast_points(plan, _predict(prepared, scaler))
        quality = _quality_summary(prepared, plan, points)
        db.store_forecast(run_id, points, quality)
        return {
            **base,
            "status": "complete",
            "forecast_points": len(points),
            "input_quality": {
                "recovered_price_hours": quality["recovered_price_hours"],
                "filled_hours": quality["filled_hours"],
            },
            "idempotent": False,
        }
    except (SourceDataIncomplete, FillNotAllowed) as error:
        code = "source_incomplete" if isinstance(error, SourceDataIncomplete) else "fill_not_allowed"
        db.mark_run(run_id, "pending", code, str(error))
        return {**base, "status": "pending", "message": str(error)}
    except Exception as error:
        db.mark_run(run_id, "failed", type(error).__name__, str(error)[:500])
        raise
