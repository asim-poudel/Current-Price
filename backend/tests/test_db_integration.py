"""Database tests against a real, disposable PostgreSQL.

Skipped unless TEST_DATABASE_URL points at a database that may be wiped:

    TEST_DATABASE_URL=postgresql://... python -m pytest tests/test_db_integration.py

Never point it at the production database: every test drops all tables.
"""

import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from forecast import db


pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="needs a disposable PostgreSQL database"
)

MIGRATIONS = sorted((Path(__file__).parents[1] / "migrations").glob("*.sql"))
UTC = timezone.utc
ORIGIN = datetime(2026, 12, 19, 23, tzinfo=UTC)


def _reset(url: str, migrations) -> None:
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "DROP TABLE IF EXISTS forecast_evaluations, forecast_points, forecast_runs, "
            "hourly_observations, rag_rate_limits CASCADE"
        )
        for migration in migrations:
            conn.execute(migration.read_text(encoding="utf-8"))


@pytest.fixture
def database(monkeypatch):
    url = os.environ["TEST_DATABASE_URL"]
    _reset(url, MIGRATIONS)
    monkeypatch.setenv("DATABASE_URL", url)
    return url


def _row(stamp, price, source="smard"):
    return {
        "timestamp_utc": stamp, "price_eur_mwh": price, "load_actual_mwh": 50_000.0,
        "load_forecast_mwh": 51_000.0, "price_source": source,
        "load_actual_source": "smard", "load_forecast_source": "smard",
    }


def test_migration_keeps_version_1_rows_and_can_run_twice(monkeypatch):
    url = os.environ["TEST_DATABASE_URL"]
    _reset(url, MIGRATIONS[:1])
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO hourly_observations (timestamp_utc, price_eur_mwh, load_actual_mwh, load_forecast_mwh) "
            "VALUES ('2026-12-18 12:00+00', 99.5, 50000, 51000)"
        )
        conn.execute(
            "INSERT INTO forecast_runs (forecast_origin_utc, model_version, model_sha256, input_start_utc, "
            "input_end_utc, status) VALUES ('2026-12-18 12:00+00', 'v1', 'x', '2026-12-11 12:00+00', "
            "'2026-12-18 11:00+00', 'pending')"
        )
        for migration in MIGRATIONS[1:] * 2:
            conn.execute(migration.read_text(encoding="utf-8"))
        row = conn.execute("SELECT price_source, price_eur_mwh FROM hourly_observations").fetchone()
        run = conn.execute("SELECT status, delivery_date, filled_price_hours FROM forecast_runs").fetchone()
    assert row == ("smard", 99.5)
    assert run == ("pending", None, 0)


def test_filled_values_never_overwrite_real_ones(database):
    stamp = datetime(2026, 12, 19, 5, tzinfo=UTC)
    db.upsert_observations([_row(stamp, 50.0, "filled_seasonal")])
    db.upsert_observations([_row(stamp, 60.0, "smard")])
    db.upsert_observations([_row(stamp, 70.0, "filled_linear")])
    with psycopg.connect(database) as conn:
        assert conn.execute("SELECT price_eur_mwh, price_source FROM hourly_observations").fetchone() == (60.0, "smard")
    db.upsert_observations([_row(stamp, 61.0, "energy_charts")])
    with psycopg.connect(database) as conn:
        assert conn.execute("SELECT price_eur_mwh, price_source FROM hourly_observations").fetchone() == (61.0, "energy_charts")


def test_unknown_source_is_rejected(database):
    with pytest.raises(psycopg.errors.CheckViolation):
        db.upsert_observations([_row(datetime(2026, 12, 19, 6, tzinfo=UTC), 1.0, "guess")])


def test_run_lifecycle_and_evaluation_ignore_filled_prices(database):
    previous_origin = ORIGIN - timedelta(days=1)
    run_id, state = db.claim_run(
        previous_origin, "cnn_lstm_v1_frozen", "hash", previous_origin - timedelta(hours=168),
        previous_origin - timedelta(hours=1), delivery_date=date(2026, 12, 19),
        gate_closure_utc=previous_origin - timedelta(hours=12), delivery_hours=24,
    )
    assert state == "claimed"
    points = [
        {"horizon": h + 1, "delivery_time_utc": previous_origin + timedelta(hours=h), "predicted_price_eur_mwh": 100.0}
        for h in range(24)
    ]
    quality = {"recovered_price_hours": 2, "filled_hours": {"price_eur_mwh": 1, "load_actual_mwh": 17, "load_forecast_mwh": 0}}
    db.store_forecast(run_id, points, quality)

    db.upsert_observations(
        [_row(previous_origin + timedelta(hours=h), 90.0, "filled_seasonal" if h == 3 else "smard") for h in range(24)]
    )
    run, rows = db.previous_forecast_rows(ORIGIN)
    assert run["id"] == run_id and run["filled_load_actual_hours"] == 17 and run["input_quality"]["recovered_price_hours"] == 2
    assert [row["actual_price_eur_mwh"] for row in rows].count(None) == 1

    db.upsert_evaluation(run_id, 23, 24, None)
    evaluation = db.latest_evaluation()
    assert (evaluation["status"], evaluation["available_actual_hours"], evaluation["expected_actual_hours"]) == ("pending", 23, 24)

    from app import app

    body = TestClient(app).get("/api/forecast/current").json()
    assert body["delivery_date"] == "2026-12-19"
    assert body["input_quality"]["filled_load_actual_hours"] == 17
    assert len(body["rows"]) == 24


def test_overdue_runs_become_missed(database):
    run_id, _ = db.claim_run(
        ORIGIN, "cnn_lstm_v1_frozen", "hash", ORIGIN - timedelta(hours=168), ORIGIN - timedelta(hours=1),
        delivery_date=date(2026, 12, 20), gate_closure_utc=ORIGIN - timedelta(hours=12), delivery_hours=24,
    )
    db.mark_run(run_id, "pending", "fill_not_allowed", "waiting")
    assert db.mark_overdue_runs_missed(ORIGIN - timedelta(hours=13)) == 0
    assert db.mark_overdue_runs_missed(ORIGIN - timedelta(hours=11)) == 1
    latest = db.latest_run()
    assert latest["status"] == "missed" and latest["error_code"] == "after_gate_closure"
    _, state = db.claim_run(
        ORIGIN, "cnn_lstm_v1_frozen", "hash", ORIGIN - timedelta(hours=168), ORIGIN - timedelta(hours=1),
        delivery_date=date(2026, 12, 20), gate_closure_utc=ORIGIN - timedelta(hours=12), delivery_hours=24,
    )
    assert state == "claimed"
