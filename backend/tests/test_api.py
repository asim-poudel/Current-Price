import pytest
from fastapi.testclient import TestClient

import app as api


@pytest.fixture
def client():
    return TestClient(api.app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("get", "/api/forecast/current", {}),
        ("get", "/api/evaluation/latest", {}),
        ("get", "/api/evaluation/latest/series", {}),
        ("post", "/api/rag/ask", {"json": {"question": "What was yesterday's MAE?"}}),
        ("post", "/api/jobs/daily-forecast", {"headers": {"Authorization": "Bearer test-secret"}}),
    ],
)
def test_missing_database_returns_sanitized_503(client, monkeypatch, method, path, kwargs):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("RATE_LIMIT_SALT", "test-salt")
    monkeypatch.setenv("CRON_SECRET", "test-secret")
    response = getattr(client, method)(path, **kwargs)
    assert response.status_code == 503
    assert response.json() == {
        "schema_version": "1.0",
        "error": {
            "code": "database_unavailable",
            "message": "The database service is unavailable.",
        },
    }
    assert "DATABASE_URL" not in response.text


def test_health_remains_available_without_database(client, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    assert response.json()["checks"] == {"model": "ok", "database": "error"}


def test_not_found_uses_public_error_contract(client, monkeypatch):
    monkeypatch.setattr(api.db, "latest_forecast", lambda: (None, []))
    response = client.get("/api/forecast/current")
    assert response.status_code == 404
    assert response.json()["schema_version"] == "1.0"
    assert response.json()["error"]["code"] == "not_found"


def test_validation_error_uses_public_error_contract(client):
    response = client.post("/api/rag/ask", json={})
    assert response.status_code == 422
    assert response.json()["error"] == {
        "code": "invalid_request",
        "message": "The request payload is invalid.",
    }


@pytest.mark.parametrize("origin", ["http://localhost:3000", "http://127.0.0.1:3000"])
def test_local_origins_pass_cors_preflight(client, origin):
    response = client.options(
        "/api/forecast/current",
        headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == origin


def _run(**overrides):
    from datetime import date, datetime, timezone

    run = {
        "status": "complete",
        "model_version": "cnn_lstm_v1_frozen",
        "forecast_origin_utc": datetime(2026, 12, 19, 23, tzinfo=timezone.utc),
        "generated_at": datetime(2026, 12, 19, 7, 4, tzinfo=timezone.utc),
        "delivery_date": date(2026, 12, 20),
        "delivery_hours": 24,
        "gate_closure_utc": datetime(2026, 12, 19, 11, tzinfo=timezone.utc),
        "filled_price_hours": 0,
        "filled_load_actual_hours": 17,
        "filled_load_forecast_hours": 0,
        "recovered_price_hours": 3,
        "input_quality": {"fill_methods": {"filled_load_ratio": 17}, "gaps": {}},
    }
    run.update(overrides)
    return run


def test_forecast_reports_delivery_day_and_input_quality(client, monkeypatch):
    monkeypatch.setattr(api.db, "latest_forecast", lambda: (_run(), []))
    body = client.get("/api/forecast/current").json()
    assert body["delivery_date"] == "2026-12-20"
    assert body["gate_closure_utc"] == "2026-12-19T11:00:00Z"
    assert body["issued_before_gate_closure"] is True
    assert body["input_quality"]["filled_load_actual_hours"] == 17
    assert body["input_quality"]["data_sources"] == ["SMARD", "Energy-Charts / Fraunhofer ISE (CC BY 4.0)"]


def test_forecast_from_before_version_2_still_serializes(client, monkeypatch):
    from datetime import datetime, timezone

    old = {
        "status": "complete",
        "model_version": "cnn_lstm_v1_frozen",
        "forecast_origin_utc": datetime(2026, 12, 18, 12, tzinfo=timezone.utc),
        "generated_at": datetime(2026, 12, 18, 13, 20, tzinfo=timezone.utc),
    }
    monkeypatch.setattr(api.db, "latest_forecast", lambda: (old, []))
    body = client.get("/api/forecast/current").json()
    assert body["delivery_date"] is None and body["issued_before_gate_closure"] is None
    assert body["input_quality"]["filled_price_hours"] == 0
    assert body["input_quality"]["data_sources"] == ["SMARD"]


def test_job_endpoint_passes_dry_run(client, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "test-secret")
    seen = {}

    def fake_run(*, dry_run=False):
        seen["dry_run"] = dry_run
        return {"schema_version": "1.0", "status": "dry_run"}

    monkeypatch.setattr(api, "run_daily_forecast", fake_run)
    response = client.post("/api/jobs/daily-forecast?dry_run=true", headers={"Authorization": "Bearer test-secret"})
    assert response.status_code == 200 and seen == {"dry_run": True}
    assert client.post("/api/jobs/daily-forecast?dry_run=true").status_code == 401
