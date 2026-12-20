"""Which delivery day a run forecasts, and the deadline it must meet.

The EPEX day-ahead auction for delivery day D+1 closes at 12:00 Berlin time on
day D. A forecast is only a forecast if it is made before that moment, so each
run on day D forecasts every hour of the next Berlin calendar day.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .timeutils import BERLIN, UTC, as_utc


GATE_CLOSURE_LOCAL = time(12, 0)


@dataclass(frozen=True)
class DeliveryPlan:
    delivery_date: date
    """Berlin calendar day being forecast (D+1)."""
    origin_utc: datetime
    """00:00 Berlin on the delivery day: the first forecast hour."""
    end_utc: datetime
    """00:00 Berlin on the day after delivery (exclusive end)."""
    delivery_hours: int
    """23 on the spring clock change, 25 on the autumn one, otherwise 24."""
    gate_closure_utc: datetime
    """12:00 Berlin on the day before delivery: the auction deadline."""


def berlin_midnight_utc(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=BERLIN).astimezone(UTC)


def plan_for_delivery(delivery_date: date) -> DeliveryPlan:
    origin = berlin_midnight_utc(delivery_date)
    end = berlin_midnight_utc(delivery_date + timedelta(days=1))
    gate = datetime.combine(
        delivery_date - timedelta(days=1), GATE_CLOSURE_LOCAL, tzinfo=BERLIN
    ).astimezone(UTC)
    return DeliveryPlan(
        delivery_date=delivery_date,
        origin_utc=origin,
        end_utc=end,
        delivery_hours=int((end - origin) / timedelta(hours=1)),
        gate_closure_utc=gate,
    )


def delivery_plan(now: datetime) -> DeliveryPlan:
    """Plan for the run made at ``now``: the next Berlin calendar day."""
    today = as_utc(now).astimezone(BERLIN).date()
    return plan_for_delivery(today + timedelta(days=1))
