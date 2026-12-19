"""Gap filling must not noticeably change real forecasts.

Uses 33 days of real SMARD data (August 2024) and the real production model.
For each of 12 delivery days, the forecast made from complete data is compared
with the forecast made after blanking out hours and filling them with the
production rules. This is a small, fast version of the 208-day experiment that
chose the rules; the limits leave room for its observed variation.
"""

import json
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from forecast import jobs
from forecast.config import SCALER_PATH, read_json
from forecast.imputation import FillPolicy
from forecast.inputs import FILL_HISTORY_HOURS, prepare_inputs
from forecast.schedule import plan_for_delivery
from forecast.timeutils import UTC


FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "fill_regression.json").read_text())
DATA = {
    datetime.fromisoformat(row[0].replace("Z", "+00:00")): dict(zip(FIXTURE["columns"][1:], row[1:]))
    for row in FIXTURE["rows"]
}
DELIVERY_DAYS = [plan_for_delivery(datetime(2024, 8, day).date()) for day in range(20, 32)]
SCALER = read_json(SCALER_PATH)


def window(origin):
    stamps = [origin - timedelta(hours=FILL_HISTORY_HOURS - k) for k in range(FILL_HISTORY_HOURS)]
    return {name: {ts: DATA[ts][name] for ts in stamps} for name in FIXTURE["columns"][1:]}, stamps


def forecast(origin, gaps):
    values, stamps = window(origin)
    for name, start, count in gaps:
        for ts in stamps[start:start + count]:
            values[name].pop(ts)
    prepared = prepare_inputs(origin, FillPolicy(), fetch_smard=lambda *_: values, fetch_backup_prices=lambda *_: {})
    return jobs._predict(prepared, SCALER)


def actual(origin):
    return np.asarray([DATA[origin + timedelta(hours=h)]["price_eur_mwh"] for h in range(24)])


SCENARIOS = {
    # name: (gaps as (series, start index in the 504-hour window, hours),
    #        largest allowed average movement of the forecast in EUR/MWh)
    # Measured with the production rules on these 12 days: 1.4, 4.6, 1.2 and 1.7.
    # Filling the same gaps with the window's average price instead moved the
    # forecast by 2.6 and 7.4, so a broken fill rule fails this test.
    "48 h price gap in the middle of the window": ([("price_eur_mwh", 394, 48)], 2.0),
    "24 h price gap ending 12 h before the origin": ([("price_eur_mwh", 468, 24)], 6.0),
    "17 unpublished hours of actual load (every day)": ([("load_actual_mwh", 487, 17)], 2.0),
    "3 h price gap close to the origin": ([("price_eur_mwh", 495, 3)], 2.5),
}


@pytest.mark.parametrize("name", SCENARIOS)
def test_filled_gaps_barely_change_the_forecast(name):
    gaps, max_shift = SCENARIOS[name]
    shifts, error_changes = [], []
    for plan in DELIVERY_DAYS:
        truth = actual(plan.origin_utc)
        complete = forecast(plan.origin_utc, [])
        filled = forecast(plan.origin_utc, gaps)
        shifts.append(np.abs(filled - complete).mean())
        error_changes.append(np.abs(filled - truth).mean() - np.abs(complete - truth).mean())
    assert np.mean(shifts) < max_shift, f"{name}: forecast moved {np.mean(shifts):.2f} EUR/MWh on average"
    # Accuracy may improve by chance, but must not clearly get worse.
    assert np.mean(error_changes) < 1.0, f"{name}: MAE rose by {np.mean(error_changes):.2f} EUR/MWh"
