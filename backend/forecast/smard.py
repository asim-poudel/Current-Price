from __future__ import annotations

import json
import math
import time
from datetime import datetime, timedelta
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .timeutils import UTC


BASE_URL = "https://www.smard.de/app/chart_data"
SERIES = {
    "price_eur_mwh": (4169, "DE-LU"),
    "load_actual_mwh": (410, "DE"),
    "load_forecast_mwh": (411, "DE"),
}


class SmardError(RuntimeError):
    pass


class SourceDataIncomplete(SmardError):
    pass


# SMARD serves hourly data in weekly files. Five files always cover the
# 504 hours (21 days) the gap-filling rules need before a forecast origin,
# even when the newest file holds only tomorrow's prices.
WEEKLY_BLOCKS = 5


def _get_json(url: str, attempts: int = 3) -> dict:
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            request = Request(url, headers={"User-Agent": "currentprice/1.0"})
            with urlopen(request, timeout=20) as response:
                if "json" not in response.headers.get_content_type():
                    raise SmardError("SMARD returned a non-JSON response.")
                payload = json.load(response)
                if not isinstance(payload, dict):
                    raise SmardError("SMARD returned an invalid JSON object.")
                return payload
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, SmardError) as error:
            last_error = error
            if attempt + 1 < attempts:
                time.sleep(2**attempt)
    raise SmardError("SMARD request failed after retries.") from last_error


def _fetch_series(filter_id: int, region: str, blocks: int = WEEKLY_BLOCKS) -> dict[datetime, float]:
    index = _get_json(f"{BASE_URL}/{filter_id}/{region}/index_hour.json")
    timestamps = index.get("timestamps")
    if not isinstance(timestamps, list) or len(timestamps) < blocks:
        raise SmardError(f"SMARD index did not contain {blocks} hourly windows.")

    result: dict[datetime, float] = {}
    for window_start in sorted(set(timestamps))[-blocks:]:
        if not isinstance(window_start, int):
            raise SmardError("SMARD index contained an invalid timestamp.")
        url = (
            f"{BASE_URL}/{filter_id}/{region}/"
            f"{filter_id}_{region}_hour_{window_start}.json"
        )
        payload = _get_json(url)
        rows = payload.get("series")
        if not isinstance(rows, list):
            raise SmardError("SMARD series payload is missing rows.")
        for row in rows:
            if not isinstance(row, list) or len(row) != 2 or not isinstance(row[0], int):
                raise SmardError("SMARD series contained a malformed row.")
            if row[1] is None:
                continue
            value = float(row[1])
            if not math.isfinite(value):
                raise SmardError("SMARD series contained a nonfinite value.")
            timestamp = datetime.fromtimestamp(row[0] / 1000, tz=UTC)
            existing = result.get(timestamp)
            if existing is not None and existing != value:
                raise SmardError("SMARD returned conflicting duplicate values.")
            result[timestamp] = value
    return result


def fetch_window(start_utc: datetime, hours: int) -> dict[str, dict[datetime, float]]:
    """Real SMARD values for ``hours`` hourly timestamps starting at ``start_utc``.

    Missing hours are simply absent from the returned dictionaries; deciding
    what to do about them is the job of the gap-filling step.
    """
    start_utc = start_utc.astimezone(UTC)
    wanted = {start_utc + timedelta(hours=offset) for offset in range(hours)}
    window: dict[str, dict[datetime, float]] = {}
    for name, (filter_id, region) in SERIES.items():
        values = _fetch_series(filter_id, region)
        window[name] = {timestamp: value for timestamp, value in values.items() if timestamp in wanted}
        if not window[name]:
            raise SourceDataIncomplete(f"SMARD returned no {name} values for the input window.")
    return window
