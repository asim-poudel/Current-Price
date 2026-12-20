from datetime import datetime, timedelta

import numpy as np
import pytest

from forecast import energy_charts
from forecast.imputation import FillNotAllowed, FillPolicy
from forecast.inputs import FILL_HISTORY_HOURS, MODEL_HOURS, prepare_inputs
from forecast.timeutils import UTC


ORIGIN = datetime(2026, 12, 19, 23, tzinfo=UTC)
START = ORIGIN - timedelta(hours=FILL_HISTORY_HOURS)
STAMPS = [START + timedelta(hours=offset) for offset in range(FILL_HISTORY_HOURS)]


def full_window():
    hours = np.arange(FILL_HISTORY_HOURS)
    price = 100 + 20 * np.sin(2 * np.pi * hours / 24)
    forecast = 55_000 + 5_000 * np.sin(2 * np.pi * hours / 24)
    return {
        "price_eur_mwh": dict(zip(STAMPS, price)),
        "load_actual_mwh": dict(zip(STAMPS, forecast * 0.98)),
        "load_forecast_mwh": dict(zip(STAMPS, forecast)),
    }


def drop(window, name, start, count):
    for stamp in STAMPS[start:start + count]:
        window[name].pop(stamp)


def test_backup_prices_are_real_and_counted_as_recovered():
    window = full_window()
    truth = dict(window["price_eur_mwh"])
    drop(window, "price_eur_mwh", FILL_HISTORY_HOURS - 10, 10)  # would otherwise have to wait
    drop(window, "load_actual_mwh", FILL_HISTORY_HOURS - 17, 17)
    requested = []

    def backup(start, end):
        requested.append((start, end))
        return {stamp: truth[stamp] for stamp in STAMPS if start <= stamp < end}

    prepared = prepare_inputs(ORIGIN, FillPolicy(), fetch_smard=lambda *_: window, fetch_backup_prices=backup)
    assert requested == [(STAMPS[-10], ORIGIN)]
    assert prepared.quality["recovered_price_hours"] == 10
    assert prepared.quality["filled_hours"] == {"price_eur_mwh": 0, "load_actual_mwh": 17, "load_forecast_mwh": 0}
    assert [row["price_source"] for row in prepared.storage_rows[-10:]] == ["energy_charts"] * 10
    assert [row["load_actual_source"] for row in prepared.storage_rows[-17:]] == ["filled_load_ratio"] * 17
    assert len(prepared.observations) == MODEL_HOURS
    assert prepared.observations[-1]["timestamp_utc"] == ORIGIN - timedelta(hours=1)
    assert all(np.isfinite(row["load_actual_mwh"]) for row in prepared.observations)


def test_backup_failure_falls_back_to_the_fill_rules():
    window = full_window()
    drop(window, "price_eur_mwh", 300, 24)

    def broken(*_):
        raise energy_charts.EnergyChartsError("offline")

    prepared = prepare_inputs(ORIGIN, FillPolicy(), fetch_smard=lambda *_: window, fetch_backup_prices=broken)
    assert prepared.quality["filled_hours"]["price_eur_mwh"] == 24
    assert "offline" in prepared.quality["backup_source_error"]
    assert prepared.quality["gaps"]["price_eur_mwh"] == [
        {
            "start_utc": STAMPS[300].isoformat().replace("+00:00", "Z"),
            "end_utc": STAMPS[323].isoformat().replace("+00:00", "Z"),
            "hours": 24,
            "method": "filled_seasonal",
        }
    ]


def test_unrecoverable_trailing_price_gap_waits():
    window = full_window()
    drop(window, "price_eur_mwh", FILL_HISTORY_HOURS - 24, 24)
    with pytest.raises(FillNotAllowed):
        prepare_inputs(ORIGIN, FillPolicy(), fetch_smard=lambda *_: window, fetch_backup_prices=lambda *_: {})


def test_energy_charts_quarter_hours_average_to_complete_hours_only():
    start = datetime(2026, 12, 19, 10, tzinfo=UTC)
    seconds = [int((start + timedelta(minutes=15 * k)).timestamp()) for k in range(7)]
    payload = {"unix_seconds": seconds, "price": [10.0, 20.0, 30.0, 40.0, 50.0, None, 70.0]}
    hourly = energy_charts.hourly_prices(payload, start, start + timedelta(hours=3))
    assert hourly == {start: 25.0}  # the 11:00 hour has only 2 of 4 values


def test_energy_charts_hourly_resolution_is_accepted():
    start = datetime(2025, 9, 1, 0, tzinfo=UTC)
    seconds = [int((start + timedelta(hours=k)).timestamp()) for k in range(3)]
    hourly = energy_charts.hourly_prices({"unix_seconds": seconds, "price": [1.0, 2.0, 3.0]}, start, start + timedelta(hours=2))
    assert hourly == {start: 1.0, start + timedelta(hours=1): 2.0}
