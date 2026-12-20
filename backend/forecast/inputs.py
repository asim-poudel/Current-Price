"""Build the model's 336-hour input window: fetch, recover, fill, record.

1. Fetch 504 hours of SMARD data ending one hour before the forecast origin.
   The model uses the last 336; the 168 hours before them are only consulted
   by the "same hour 7 days earlier" fill rule.
2. Ask Energy-Charts for any price hour SMARD is missing (real data, so it is
   stored as real and never counted as filled).
3. Fill the remaining gaps with the rules in ``imputation.py``.
4. Return the complete 336-hour window, rows for the database (each value
   tagged with where it came from) and a quality summary for the run.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

import numpy as np

from . import energy_charts, smard
from .imputation import (
    FILL_METHODS,
    KIND_LOAD_ACTUAL,
    KIND_LOAD_FORECAST,
    KIND_PRICE,
    FilledSeries,
    FillPolicy,
    fill_series,
)
from .timeutils import as_utc, iso_utc


MODEL_HOURS = 336
FILL_HISTORY_HOURS = 504
SOURCE_SMARD = "smard"
SOURCE_ENERGY_CHARTS = "energy_charts"
REAL_SOURCES = (SOURCE_SMARD, SOURCE_ENERGY_CHARTS)

SERIES_KIND = {
    "price_eur_mwh": KIND_PRICE,
    "load_actual_mwh": KIND_LOAD_ACTUAL,
    "load_forecast_mwh": KIND_LOAD_FORECAST,
}
SOURCE_COLUMN = {
    "price_eur_mwh": "price_source",
    "load_actual_mwh": "load_actual_source",
    "load_forecast_mwh": "load_forecast_source",
}


@dataclass
class PreparedInputs:
    observations: list[dict]
    """336 complete rows in the format ``build_feature_matrix`` expects."""
    storage_rows: list[dict]
    """The same rows plus a source tag per value, for ``hourly_observations``."""
    quality: dict
    """What was recovered and filled, stored with the forecast run."""


def _gap_ranges(timestamps: list[datetime], methods: list[str | None], start: int) -> list[dict]:
    ranges: list[dict] = []
    index = start
    while index < len(methods):
        method = methods[index]
        if not method:
            index += 1
            continue
        end = index
        while end + 1 < len(methods) and methods[end + 1] == method:
            end += 1
        ranges.append(
            {
                "start_utc": iso_utc(timestamps[index]),
                "end_utc": iso_utc(timestamps[end]),
                "hours": end - index + 1,
                "method": method,
            }
        )
        index = end + 1
    return ranges


def prepare_inputs(
    origin_utc: datetime,
    policy: FillPolicy,
    *,
    fetch_smard: Callable[[datetime, int], dict[str, dict[datetime, float]]] = smard.fetch_window,
    fetch_backup_prices: Callable[[datetime, datetime], dict[datetime, float]] = energy_charts.fetch_prices,
) -> PreparedInputs:
    origin_utc = as_utc(origin_utc)
    history_start = origin_utc - timedelta(hours=FILL_HISTORY_HOURS)
    timestamps = [history_start + timedelta(hours=offset) for offset in range(FILL_HISTORY_HOURS)]
    target_start = FILL_HISTORY_HOURS - MODEL_HOURS

    raw = fetch_smard(history_start, FILL_HISTORY_HOURS)
    values = {
        name: np.asarray([raw.get(name, {}).get(ts, np.nan) for ts in timestamps], dtype=np.float64)
        for name in SERIES_KIND
    }
    sources = {
        name: [SOURCE_SMARD if np.isfinite(value) else None for value in values[name]]
        for name in SERIES_KIND
    }

    # Step 2: real prices from the backup source.
    recovered: list[int] = []
    backup_error: str | None = None
    missing_prices = [index for index, value in enumerate(values["price_eur_mwh"]) if not np.isfinite(value)]
    if missing_prices:
        first, last = timestamps[missing_prices[0]], timestamps[missing_prices[-1]]
        try:
            backup = fetch_backup_prices(first, last + timedelta(hours=1))
        except Exception as error:  # the backup is best effort
            backup = {}
            backup_error = f"{type(error).__name__}: {str(error)[:200]}"
        for index in missing_prices:
            price = backup.get(timestamps[index])
            if price is not None and np.isfinite(price):
                values["price_eur_mwh"][index] = float(price)
                sources["price_eur_mwh"][index] = SOURCE_ENERGY_CHARTS
                if index >= target_start:
                    recovered.append(index)

    # Step 3: fill. Forecast load first, because actual load is filled from it.
    filled: dict[str, FilledSeries] = {}
    filled["load_forecast_mwh"] = fill_series(
        values["load_forecast_mwh"], kind=KIND_LOAD_FORECAST, target_start=target_start, policy=policy
    )
    filled["load_actual_mwh"] = fill_series(
        values["load_actual_mwh"],
        kind=KIND_LOAD_ACTUAL,
        target_start=target_start,
        policy=policy,
        partner=filled["load_forecast_mwh"].values,
        partner_real=np.isfinite(values["load_forecast_mwh"]),
    )
    filled["price_eur_mwh"] = fill_series(
        values["price_eur_mwh"], kind=KIND_PRICE, target_start=target_start, policy=policy
    )

    observations: list[dict] = []
    storage_rows: list[dict] = []
    for index in range(target_start, FILL_HISTORY_HOURS):
        row = {"timestamp_utc": timestamps[index]}
        stored = {"timestamp_utc": timestamps[index]}
        for name, series in filled.items():
            row[name] = float(series.values[index])
            stored[name] = row[name]
            stored[SOURCE_COLUMN[name]] = series.methods[index] or sources[name][index]
        observations.append(row)
        storage_rows.append(stored)

    recovered_set = set(recovered)
    filled_counts = {name: len(series.filled_positions(target_start)) for name, series in filled.items()}
    method_counts = {
        method: sum(series.methods[target_start:].count(method) for series in filled.values())
        for method in FILL_METHODS
    }
    quality = {
        "fill_policy": "fill_with_flags_v1",
        "window_start_utc": iso_utc(timestamps[target_start]),
        "window_end_utc": iso_utc(timestamps[-1]),
        "recovered_price_hours": len(recovered),
        "backup_source": energy_charts.ATTRIBUTION if recovered else None,
        "backup_source_error": backup_error,
        "filled_hours": filled_counts,
        "fill_methods": {method: count for method, count in method_counts.items() if count},
        "gaps": {
            name: _gap_ranges(timestamps, series.methods, target_start)
            for name, series in filled.items()
            if filled_counts[name]
        },
        "recovered_ranges": _gap_ranges(
            timestamps,
            [SOURCE_ENERGY_CHARTS if index in recovered_set else None for index in range(FILL_HISTORY_HOURS)],
            target_start,
        ),
    }
    return PreparedInputs(observations=observations, storage_rows=storage_rows, quality=quality)
