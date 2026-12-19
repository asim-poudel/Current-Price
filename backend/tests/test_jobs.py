from datetime import datetime, timedelta

import numpy as np
import pytest

from forecast import jobs
from forecast.imputation import FillNotAllowed
from forecast.inputs import PreparedInputs
from forecast.schedule import plan_for_delivery
from forecast.timeutils import UTC


class FakeDb:
    def __init__(self, claim_state="claimed"):
        self.claim_state = claim_state
        self.calls = []

    def install(self, monkeypatch):
        for name in (
            "mark_overdue_runs_missed", "claim_run", "mark_run", "upsert_observations",
            "previous_forecast_rows", "upsert_evaluation", "store_forecast",
        ):
            monkeypatch.setattr(jobs.db, name, getattr(self, name))

    def mark_overdue_runs_missed(self, now):
        self.calls.append(("overdue", now))
        return 0

    def claim_run(self, origin, *args, **kwargs):
        self.calls.append(("claim", origin, kwargs))
        return 7, self.claim_state

    def mark_run(self, run_id, status, code, message):
        self.calls.append(("mark", status, code))

    def upsert_observations(self, rows):
        self.calls.append(("upsert", len(rows)))

    def previous_forecast_rows(self, origin):
        return None, []

    def upsert_evaluation(self, *args):
        self.calls.append(("evaluation", args))

    def store_forecast(self, run_id, points, quality):
        self.calls.append(("store", points, quality))

    def names(self):
        return [call[0] for call in self.calls]


def fake_prepared(origin):
    rows = []
    for offset in range(336, 0, -1):
        stamp = origin - timedelta(hours=offset)
        rows.append({"timestamp_utc": stamp, "price_eur_mwh": 90.0, "load_actual_mwh": 55_000.0, "load_forecast_mwh": 55_500.0})
    quality = {"recovered_price_hours": 0, "filled_hours": {"price_eur_mwh": 0, "load_actual_mwh": 17, "load_forecast_mwh": 0}}
    return PreparedInputs(observations=rows, storage_rows=rows, quality=quality)


@pytest.fixture
def stubs(monkeypatch):
    monkeypatch.setattr(jobs, "_predict", lambda prepared, scaler: np.arange(24, dtype=float))
    monkeypatch.setattr(jobs, "prepare_inputs", lambda origin, policy: fake_prepared(origin))
    return monkeypatch


def test_morning_run_stores_a_full_delivery_day(stubs):
    fake = FakeDb()
    fake.install(stubs)
    result = jobs.run_daily_forecast(datetime(2026, 12, 19, 7, 5, tzinfo=UTC))
    assert result["status"] == "complete" and result["delivery_date"] == "2026-12-20"
    assert result["forecast_origin_utc"] == "2026-12-19T23:00:00Z"
    assert fake.names() == ["overdue", "claim", "upsert", "store"]
    claim = fake.calls[1]
    assert claim[2]["delivery_hours"] == 24 and claim[2]["gate_closure_utc"] == datetime(2026, 12, 19, 11, tzinfo=UTC)
    points, quality = fake.calls[-1][1], fake.calls[-1][2]
    assert len(points) == 24 and points[0]["delivery_time_utc"] == datetime(2026, 12, 19, 23, tzinfo=UTC)
    assert quality["unforecast_delivery_hours"] == 0


def test_run_after_the_auction_deadline_is_missed(stubs):
    fake = FakeDb()
    fake.install(stubs)
    result = jobs.run_daily_forecast(datetime(2026, 12, 19, 11, 0, tzinfo=UTC))  # 12:00 Berlin
    assert result["status"] == "missed"
    assert ("mark", "missed", "after_gate_closure") in fake.calls
    assert "upsert" not in fake.names() and "store" not in fake.names()


def test_fill_rule_violation_keeps_the_run_pending(stubs):
    fake = FakeDb()
    fake.install(stubs)

    def refuse(origin, policy):
        raise FillNotAllowed("Price is missing for the last 13 hour(s) before the forecast origin")

    stubs.setattr(jobs, "prepare_inputs", refuse)
    result = jobs.run_daily_forecast(datetime(2026, 12, 19, 6, 10, tzinfo=UTC))
    assert result["status"] == "pending" and "13 hour" in result["message"]
    assert ("mark", "pending", "fill_not_allowed") in fake.calls


def test_completed_run_is_not_repeated(stubs):
    fake = FakeDb(claim_state="complete")
    fake.install(stubs)
    stubs.setattr(jobs, "prepare_inputs", lambda *args: pytest.fail("refetched a completed run"))
    result = jobs.run_daily_forecast(datetime(2026, 12, 19, 8, 0, tzinfo=UTC))
    assert result["status"] == "complete" and result["idempotent"] is True


def test_dry_run_writes_nothing(stubs):
    fake = FakeDb()
    fake.install(stubs)
    result = jobs.run_daily_forecast(datetime(2026, 12, 19, 15, 0, tzinfo=UTC), dry_run=True)
    assert result["status"] == "dry_run" and result["forecast_points"] == 24
    assert fake.calls == []


@pytest.mark.parametrize(("delivery", "points", "unforecast"), [("2027-03-28", 23, 0), ("2026-10-25", 24, 1)])
def test_clock_change_days(delivery, points, unforecast):
    plan = plan_for_delivery(datetime.fromisoformat(delivery).date())
    result = jobs.forecast_points(plan, np.arange(24, dtype=float))
    assert len(result) == points
    assert plan.delivery_hours - len(result) == unforecast
    assert len({point["delivery_time_utc"] for point in result}) == points


def test_evaluation_waits_for_real_prices(monkeypatch):
    origin = datetime(2026, 12, 19, 23, tzinfo=UTC)
    rows = [
        {"horizon": h + 1, "delivery_time_utc": origin - timedelta(hours=24 - h), "predicted_price_eur_mwh": 100.0,
         "actual_price_eur_mwh": None if h == 5 else 90.0}
        for h in range(24)
    ]
    stored = {}
    monkeypatch.setattr(jobs.db, "previous_forecast_rows", lambda _: ({"id": 3}, rows))
    monkeypatch.setattr(jobs.db, "upsert_evaluation", lambda *args: stored.setdefault("args", args))
    jobs.evaluate_previous(origin)
    assert stored["args"] == (3, 23, 24, None)

    rows[5]["actual_price_eur_mwh"] = 80.0
    stored.clear()
    jobs.evaluate_previous(origin)
    run_id, available, expected, metrics = stored["args"]
    assert (available, expected) == (24, 24) and metrics["evaluated_hours"] == 24
