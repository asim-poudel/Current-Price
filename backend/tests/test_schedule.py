from datetime import date, datetime

import pytest

from forecast.jobs import canonical_origin
from forecast.schedule import delivery_plan, plan_for_delivery
from forecast.timeutils import UTC


def test_winter_run_forecasts_next_berlin_day():
    plan = delivery_plan(datetime(2026, 12, 19, 7, 0, tzinfo=UTC))
    assert plan.delivery_date == date(2026, 12, 20)
    assert plan.origin_utc == datetime(2026, 12, 19, 23, 0, tzinfo=UTC)  # 00:00 CET
    assert plan.end_utc == datetime(2026, 12, 20, 23, 0, tzinfo=UTC)
    assert plan.delivery_hours == 24
    assert plan.gate_closure_utc == datetime(2026, 12, 19, 11, 0, tzinfo=UTC)  # 12:00 CET


def test_summer_run_uses_cest_offsets():
    plan = delivery_plan(datetime(2026, 7, 14, 6, 0, tzinfo=UTC))
    assert plan.delivery_date == date(2026, 7, 15)
    assert plan.origin_utc == datetime(2026, 7, 14, 22, 0, tzinfo=UTC)  # 00:00 CEST
    assert plan.gate_closure_utc == datetime(2026, 7, 14, 10, 0, tzinfo=UTC)  # 12:00 CEST


@pytest.mark.parametrize(
    ("delivery", "hours"),
    [(date(2027, 3, 28), 23), (date(2026, 10, 25), 25), (date(2026, 10, 26), 24)],
)
def test_clock_change_days_have_23_or_25_hours(delivery, hours):
    assert plan_for_delivery(delivery).delivery_hours == hours


def test_berlin_date_decides_the_delivery_day_after_utc_midnight():
    # 23:30 UTC on 19 Dec is already 00:30 on 20 Dec in Berlin.
    plan = delivery_plan(datetime(2026, 12, 19, 23, 30, tzinfo=UTC))
    assert plan.delivery_date == date(2026, 12, 21)


def test_canonical_origin_is_next_berlin_midnight():
    assert canonical_origin(datetime(2026, 12, 19, 8, 0, tzinfo=UTC)) == datetime(2026, 12, 19, 23, tzinfo=UTC)
