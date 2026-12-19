"""Backup source for missing day-ahead prices: Energy-Charts (Fraunhofer ISE).

Energy-Charts republishes the official EPEX day-ahead prices for the DE-LU
bidding zone. Since 1 October 2025 the auction clears every 15 minutes; an
hourly value is the mean of the four quarter-hours, which is how SMARD builds
its hourly series too. An hour is only returned when all of its quarter-hours
are present. Data licence: CC BY 4.0, attribution "Energy-Charts / Fraunhofer ISE".
"""

from __future__ import annotations

import json
import math
import time
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .timeutils import UTC, as_utc


BASE_URL = "https://api.energy-charts.info/price"
BIDDING_ZONE = "DE-LU"
ATTRIBUTION = "Energy-Charts / Fraunhofer ISE (CC BY 4.0)"


class EnergyChartsError(RuntimeError):
    pass


def _get_json(url: str, attempts: int = 2) -> dict:
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            request = Request(url, headers={"User-Agent": "currentprice/2.0"})
            with urlopen(request, timeout=20) as response:
                payload = json.load(response)
                if not isinstance(payload, dict):
                    raise EnergyChartsError("Energy-Charts returned an invalid JSON object.")
                return payload
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, EnergyChartsError) as error:
            last_error = error
            if attempt + 1 < attempts:
                time.sleep(1 + attempt)
    raise EnergyChartsError("Energy-Charts request failed after retries.") from last_error


def hourly_prices(payload: dict, start_utc: datetime, end_utc: datetime) -> dict[datetime, float]:
    """Average complete hours of a price payload; ``end_utc`` is exclusive."""
    seconds = payload.get("unix_seconds")
    prices = payload.get("price")
    if not isinstance(seconds, list) or not isinstance(prices, list) or len(seconds) != len(prices):
        raise EnergyChartsError("Energy-Charts price payload is malformed.")
    points = sorted(
        (int(second), float(price))
        for second, price in zip(seconds, prices)
        if isinstance(second, (int, float)) and isinstance(price, (int, float)) and math.isfinite(price)
    )
    if not points:
        return {}
    steps = [later[0] - earlier[0] for earlier, later in zip(points, points[1:]) if later[0] > earlier[0]]
    step = min(steps) if steps else 3600
    if step not in (900, 3600):
        raise EnergyChartsError(f"Unexpected Energy-Charts resolution: {step} seconds.")
    per_hour = 3600 // step

    buckets: dict[datetime, dict[int, float]] = defaultdict(dict)
    for second, price in points:
        instant = datetime.fromtimestamp(second, tz=UTC)
        hour = instant.replace(minute=0, second=0, microsecond=0)
        buckets[hour][second] = price
    start_utc, end_utc = as_utc(start_utc), as_utc(end_utc)
    return {
        hour: sum(values.values()) / per_hour
        for hour, values in buckets.items()
        if len(values) == per_hour and start_utc <= hour < end_utc
    }


def fetch_prices(start_utc: datetime, end_utc: datetime) -> dict[datetime, float]:
    """Hourly DE-LU prices for ``start_utc`` (inclusive) to ``end_utc`` (exclusive)."""
    start_utc, end_utc = as_utc(start_utc), as_utc(end_utc)
    query_end = end_utc + timedelta(hours=1)  # the API treats "end" loosely; trimmed below
    url = (
        f"{BASE_URL}?bzn={BIDDING_ZONE}"
        f"&start={start_utc:%Y-%m-%dT%H:%MZ}&end={query_end:%Y-%m-%dT%H:%MZ}"
    )
    return hourly_prices(_get_json(url), start_utc, end_utc)
