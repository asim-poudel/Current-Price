import math

import numpy as np
import pytest

from forecast.imputation import (
    METHOD_LINEAR,
    METHOD_LOAD_RATIO,
    METHOD_SEASONAL,
    FillNotAllowed,
    FillPolicy,
    fill_series,
    gap_runs,
)


POLICY = FillPolicy()
N = 504
TARGET = 168  # first index the model uses


def series(base=100.0):
    """A clean daily/weekly pattern so expected fills are easy to compute."""
    hours = np.arange(N)
    return base + 10 * np.sin(2 * np.pi * hours / 24) + 3 * np.sin(2 * np.pi * hours / 168) + hours * 0.01


def test_gap_runs_finds_each_stretch():
    assert gap_runs([False, True, True, False, True]) == [(1, 2), (4, 4)]
    assert gap_runs([False, False]) == []


def test_three_hour_gap_is_a_straight_line():
    values = series()
    original = values.copy()
    values[300:303] = np.nan
    result = fill_series(values, kind="price", target_start=TARGET, policy=POLICY)
    left, right = original[299], original[303]
    np.testing.assert_allclose(result.values[300:303], [left + (right - left) * k / 4 for k in (1, 2, 3)])
    assert result.methods[300:303] == [METHOD_LINEAR] * 3


def test_long_gap_uses_mean_of_week_day_before_and_day_after():
    values = series()
    original = values.copy()
    values[300:306] = np.nan  # ends long before the origin
    result = fill_series(values, kind="price", target_start=TARGET, policy=POLICY)
    for index in range(300, 306):
        expected = np.mean([original[index - 168], original[index - 24], original[index + 24]])
        assert math.isclose(result.values[index], expected)
    assert set(result.methods[300:306]) == {METHOD_SEASONAL}


def test_day_after_is_skipped_when_it_is_at_or_after_the_origin():
    values = series()
    original = values.copy()
    # Gap of 5 hours ending 12 hours before the origin: t+24 is beyond the window.
    values[N - 17:N - 12] = np.nan
    result = fill_series(values, kind="price", target_start=TARGET, policy=POLICY)
    for index in range(N - 17, N - 12):
        assert index + 24 >= N
        expected = np.mean([original[index - 168], original[index - 24]])
        assert math.isclose(result.values[index], expected)


def test_filled_values_are_never_used_as_references():
    values = series()
    original = values.copy()
    values[300:330] = np.nan  # 30 hours: t-24 of the later hours is itself missing
    result = fill_series(values, kind="price", target_start=TARGET, policy=POLICY)
    index = 326  # t-24 = 302 is missing, t+24 = 350 is real
    expected = np.mean([original[index - 168], original[index + 24]])
    assert math.isclose(result.values[index], expected)


def test_price_gap_reaching_the_origin_waits():
    values = series()
    values[-13:] = np.nan
    with pytest.raises(FillNotAllowed, match="last 13 hour"):
        fill_series(values, kind="price", target_start=TARGET, policy=POLICY)


def test_long_price_gap_close_to_the_origin_waits():
    values = series()
    values[N - 15:N - 5] = np.nan  # ends 5 hours before the origin
    with pytest.raises(FillNotAllowed, match="at least 12 hours"):
        fill_series(values, kind="price", target_start=TARGET, policy=POLICY)


def test_short_price_gap_close_to_the_origin_is_still_linear():
    values = series()
    values[N - 4:N - 2] = np.nan
    result = fill_series(values, kind="price", target_start=TARGET, policy=POLICY)
    assert result.methods[N - 4:N - 2] == [METHOD_LINEAR] * 2


def test_too_many_filled_price_hours_wait():
    values = series()
    values[200:250] = np.nan
    values[260:290] = np.nan  # 80 hours in total, limit is 72
    with pytest.raises(FillNotAllowed, match="limit is 72"):
        fill_series(values, kind="price", target_start=TARGET, policy=POLICY)


def test_fill_outside_the_recent_price_range_waits():
    values = series()
    values[:TARGET] += 500  # the week-ago references come from a very different price level
    values[170:180] = np.nan
    with pytest.raises(FillNotAllowed, match="outside the range"):
        fill_series(values, kind="price", target_start=TARGET, policy=POLICY)


def test_no_reference_values_waits():
    values = series()
    values[:] = np.nan
    values[TARGET - 1] = 50.0
    values[TARGET + 40:] = 60.0  # 7 days, 1 day before and 1 day after the first gap hour are all missing
    with pytest.raises(FillNotAllowed, match="No real reference"):
        fill_series(values, kind="load_forecast", target_start=TARGET, policy=POLICY)


def test_gaps_only_in_reference_history_are_left_alone():
    values = series()
    values[10:40] = np.nan
    result = fill_series(values, kind="price", target_start=TARGET, policy=POLICY)
    assert np.isnan(result.values[10:40]).all()
    assert not any(result.methods)


def test_actual_load_trailing_gap_uses_forecast_ratio():
    forecast = series(50_000)
    actual = forecast * 0.97
    actual[-17:] = np.nan  # not yet published at run time
    result = fill_series(
        actual,
        kind="load_actual",
        target_start=TARGET,
        policy=POLICY,
        partner=forecast,
        partner_real=np.ones(N, dtype=bool),
    )
    np.testing.assert_allclose(result.values[-17:], forecast[-17:] * 0.97)
    assert result.methods[-17:] == [METHOD_LOAD_RATIO] * 17


def test_policy_reads_config_values():
    policy = FillPolicy.from_config({"gap_fill": {"short_gap_hours": 2, "max_filled_price_hours": 10}})
    assert policy.short_gap_hours == 2 and policy.max_filled_price_hours == 10
    assert FillPolicy.from_config({}) == FillPolicy()
