"""Fill missing hours in the model's input window.

Rules (agreed December 2026, tested on 208 historical days):

1. A gap of ``short_gap_hours`` (3) or fewer, with real values on both sides,
   is filled with a straight line between those two values.
2. A longer gap is filled hour by hour with the average of whichever of these
   real values exist: the same hour 7 days earlier, 1 day earlier and 1 day
   later. "1 day later" is only used if it is still before the forecast
   origin, so the fill never uses information from the future.
3. Price only: a gap may not run up to the origin, and a long gap must end at
   least ``price_protected_hours`` (12) before it. These hours drive the
   forecast most strongly; no statistical fill is good enough there.
4. Actual load: filled from the TSO's forecast load for the same hours,
   scaled by the recent ratio actual/forecast. Under the pre-auction schedule
   the last ~17 hours of actual load are always unpublished, so this rule runs
   every day.
5. Safety limits: at most ``max_filled_price_hours`` filled price hours and
   ``max_filled_load_hours`` filled load hours per window, and no filled price
   may sit far outside the range of the real prices in the window.

If a rule cannot be applied, ``FillNotAllowed`` is raised and the run waits.
Only real values (SMARD or the Energy-Charts backup) are ever used as edges,
references or ratios; a filled value is never used to fill another one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

import numpy as np


METHOD_LINEAR = "filled_linear"
METHOD_SEASONAL = "filled_seasonal"
METHOD_LOAD_RATIO = "filled_load_ratio"
FILL_METHODS = (METHOD_LINEAR, METHOD_SEASONAL, METHOD_LOAD_RATIO)

KIND_PRICE = "price"
KIND_LOAD_ACTUAL = "load_actual"
KIND_LOAD_FORECAST = "load_forecast"


class FillNotAllowed(ValueError):
    """The window cannot be completed without breaking a fill rule."""


@dataclass(frozen=True)
class FillPolicy:
    short_gap_hours: int = 3
    seasonal_offsets_hours: tuple[int, ...] = (-168, -24, 24)
    price_protected_hours: int = 12
    max_filled_price_hours: int = 72
    max_filled_load_hours: int = 96
    price_range_guard_hours: int = 336
    price_range_margin_fraction: float = 0.10
    load_ratio_hours: int = 168

    @classmethod
    def from_config(cls, config: dict) -> "FillPolicy":
        settings = config.get("gap_fill") or {}
        defaults = cls()
        return cls(
            short_gap_hours=int(settings.get("short_gap_hours", defaults.short_gap_hours)),
            seasonal_offsets_hours=tuple(
                int(value)
                for value in settings.get(
                    "seasonal_reference_offsets_hours", defaults.seasonal_offsets_hours
                )
            ),
            price_protected_hours=int(
                settings.get("price_protected_hours_before_origin", defaults.price_protected_hours)
            ),
            max_filled_price_hours=int(
                settings.get("max_filled_price_hours", defaults.max_filled_price_hours)
            ),
            max_filled_load_hours=int(
                settings.get("max_filled_load_hours", defaults.max_filled_load_hours)
            ),
            price_range_guard_hours=int(
                settings.get("price_range_guard_hours", defaults.price_range_guard_hours)
            ),
            price_range_margin_fraction=float(
                settings.get("price_range_margin_fraction", defaults.price_range_margin_fraction)
            ),
            load_ratio_hours=int(settings.get("load_ratio_hours", defaults.load_ratio_hours)),
        )


@dataclass
class FilledSeries:
    values: np.ndarray
    methods: list[str | None] = field(default_factory=list)

    def filled_positions(self, start: int = 0) -> list[int]:
        return [index for index in range(start, len(self.methods)) if self.methods[index]]


def gap_runs(missing: Sequence[bool]) -> list[tuple[int, int]]:
    """Inclusive (start, end) index pairs of consecutive missing positions."""
    runs: list[tuple[int, int]] = []
    start: int | None = None
    for index, is_missing in enumerate(missing):
        if is_missing and start is None:
            start = index
        elif not is_missing and start is not None:
            runs.append((start, index - 1))
            start = None
    if start is not None:
        runs.append((start, len(missing) - 1))
    return runs


def _seasonal_value(values: np.ndarray, real: np.ndarray, index: int, policy: FillPolicy) -> float | None:
    # The array ends one hour before the origin, so "before the origin" simply
    # means "inside the array".
    references = [
        values[index + offset]
        for offset in policy.seasonal_offsets_hours
        if 0 <= index + offset < len(values) and real[index + offset]
    ]
    return float(np.mean(references)) if references else None


def _load_ratio(actual: np.ndarray, forecast: np.ndarray, forecast_real: np.ndarray, hours: int) -> float | None:
    both = np.flatnonzero(np.isfinite(actual) & forecast_real & (forecast != 0))
    if both.size == 0:
        return None
    recent = both[-hours:]
    ratio = float(np.median(actual[recent] / forecast[recent]))
    return ratio if np.isfinite(ratio) and ratio > 0 else None


def fill_series(
    values: Sequence[float],
    *,
    kind: str,
    target_start: int,
    policy: FillPolicy,
    partner: Sequence[float] | None = None,
    partner_real: Sequence[bool] | None = None,
) -> FilledSeries:
    """Fill the gaps of one hourly series that ends one hour before the origin.

    ``values`` holds NaN for missing hours. Positions before ``target_start``
    are history used only as references; gaps that lie entirely there are left
    alone. For actual load, ``partner`` is the (already complete) forecast load
    and ``partner_real`` marks which of its values are real.
    """
    if kind not in (KIND_PRICE, KIND_LOAD_ACTUAL, KIND_LOAD_FORECAST):
        raise ValueError(f"Unknown series kind: {kind}")
    original = np.asarray(values, dtype=np.float64)
    count = original.size
    real = np.isfinite(original)
    filled = original.copy()
    methods: list[str | None] = [None] * count

    ratio: float | None = None
    if kind == KIND_LOAD_ACTUAL and partner is not None:
        partner_values = np.asarray(partner, dtype=np.float64)
        partner_mask = (
            np.asarray(partner_real, dtype=bool)
            if partner_real is not None
            else np.isfinite(partner_values)
        )
        ratio = _load_ratio(original, partner_values, partner_mask, policy.load_ratio_hours)
    else:
        partner_values = None

    for start, end in gap_runs(~real):
        if end < target_start:
            continue
        length = end - start + 1
        has_left = start > 0
        has_right = end < count - 1
        if length <= policy.short_gap_hours and has_left and has_right:
            left, right = original[start - 1], original[end + 1]
            for step in range(length):
                weight = (step + 1) / (length + 1)
                filled[start + step] = (1 - weight) * left + weight * right
                methods[start + step] = METHOD_LINEAR
            continue

        if kind == KIND_PRICE:
            real_hours_after_gap = count - 1 - end
            if not has_right:
                raise FillNotAllowed(
                    f"Price is missing for the last {length} hour(s) before the forecast origin; "
                    "these hours are never estimated."
                )
            if real_hours_after_gap < policy.price_protected_hours:
                raise FillNotAllowed(
                    f"A {length}-hour price gap ends {real_hours_after_gap} hour(s) before the "
                    f"forecast origin; long gaps must end at least {policy.price_protected_hours} "
                    "hours before it."
                )

        for index in range(start, end + 1):
            if (
                ratio is not None
                and partner_values is not None
                and np.isfinite(partner_values[index])
            ):
                filled[index] = partner_values[index] * ratio
                methods[index] = METHOD_LOAD_RATIO
                continue
            estimate = _seasonal_value(original, real, index, policy)
            if estimate is None:
                raise FillNotAllowed(
                    f"No real reference value (7 days earlier, 1 day earlier or 1 day later) "
                    f"exists for a missing {kind.replace('_', ' ')} hour."
                )
            filled[index] = estimate
            methods[index] = METHOD_SEASONAL

    target_filled = sum(1 for method in methods[target_start:] if method)
    limit = policy.max_filled_price_hours if kind == KIND_PRICE else policy.max_filled_load_hours
    if target_filled > limit:
        raise FillNotAllowed(
            f"{target_filled} {kind.replace('_', ' ')} hours would need filling; the limit is {limit}."
        )

    if kind == KIND_PRICE and target_filled:
        recent = original[max(target_start, count - policy.price_range_guard_hours):]
        recent = recent[np.isfinite(recent)]
        if recent.size:
            low, high = float(recent.min()), float(recent.max())
            margin = policy.price_range_margin_fraction * max(high - low, 1.0)
            outside = [
                index
                for index in range(target_start, count)
                if methods[index] and not (low - margin <= filled[index] <= high + margin)
            ]
            if outside:
                raise FillNotAllowed(
                    f"{len(outside)} filled price hour(s) fall outside the range of the real "
                    f"prices in the window ({low:.2f} to {high:.2f} EUR/MWh, plus a "
                    f"{policy.price_range_margin_fraction:.0%} margin)."
                )

    if not np.isfinite(filled[target_start:]).all():
        raise FillNotAllowed(f"The {kind.replace('_', ' ')} window could not be completed.")
    return FilledSeries(values=filled, methods=methods)
