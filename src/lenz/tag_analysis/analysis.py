from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
import statistics
from typing import Iterable, Mapping, Sequence

from lenz.models import (
    Condition,
    TagIdentity,
    historian_map_is_discrete,
)
from lenz.trend_controls import (
    rolling_average_points,
    split_trend_segments,
)


@dataclass(frozen=True)
class AnalysisMarker:
    label: str
    time: datetime
    include_in_excel: bool = True


@dataclass(frozen=True)
class PreprocessCondition:
    condition: Condition
    lookback: timedelta

    def __post_init__(self) -> None:
        if self.lookback <= timedelta(0):
            raise ValueError("A pre-process lookback must be positive.")

    @property
    def lookback_minutes(self) -> int:
        return max(1, int(round(self.lookback.total_seconds() / 60.0)))


@dataclass(frozen=True)
class SeriesMetrics:
    identity: TagIdentity
    samples: int
    median: float | None
    before_median: float | None
    after_median: float | None
    median_shift: float | None
    median_shift_percent: float | None
    trend_per_hour: float | None
    start_value: float | None
    endpoint_value: float | None
    endpoint_time: datetime | None
    elapsed_to_endpoint: timedelta | None
    longest_gap: timedelta | None


def slider_position_to_time(
    start: datetime,
    end: datetime,
    position: float,
    *,
    maximum: float = 1000.0,
) -> datetime:
    if end < start:
        raise ValueError("The range end must be on or after its start.")
    if maximum <= 0:
        raise ValueError("The slider maximum must be positive.")
    fraction = min(max(float(position) / maximum, 0.0), 1.0)
    return start + (end - start) * fraction


def time_to_slider_position(
    start: datetime,
    end: datetime,
    value: datetime,
    *,
    maximum: float = 1000.0,
) -> float:
    if end < start:
        raise ValueError("The range end must be on or after its start.")
    if maximum <= 0:
        raise ValueError("The slider maximum must be positive.")
    span = (end - start).total_seconds()
    if span <= 0:
        return 0.0
    fraction = (value - start).total_seconds() / span
    return min(max(fraction, 0.0), 1.0) * maximum


def numeric_series(
    rows: Iterable[Sequence[object]],
    identities: Sequence[TagIdentity],
) -> dict[tuple[str, str, str], list[tuple[datetime, float]]]:
    identity_by_key = {
        identity.key: identity for identity in identities if identity.numeric
    }
    wanted = set(identity_by_key)
    output: dict[tuple[str, str, str], list[tuple[datetime, float]]] = {
        identity.key: [] for identity in identities if identity.numeric
    }
    for row in rows:
        if len(row) < 8 or not isinstance(row[0], datetime):
            continue
        key = (str(row[6]), str(row[7]), str(row[1]))
        if key not in wanted:
            continue
        try:
            value = float(str(row[2]).replace(",", "").strip())
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            identity = identity_by_key[key]
            timestamp = row[0]
            if (
                identity.source_kind == "historian"
                and historian_map_is_discrete(identity.map_name)
                and len(row) > 8
                and isinstance(row[8], datetime)
            ):
                timestamp = row[8]
            output[key].append((timestamp, value))
    for points in output.values():
        points.sort(key=lambda point: point[0])
    return output


def rolling_average(
    points: Sequence[tuple[datetime, float]],
    window_samples: int,
) -> tuple[tuple[datetime, float], ...]:
    """Return a trailing average while retaining every source timestamp."""
    if window_samples < 1:
        raise ValueError("The rolling-average window must be at least one sample.")
    return tuple(rolling_average_points(points, window_samples))


def split_discontinuous_points(
    points: Sequence[tuple[datetime, float]],
    *,
    gap_multiplier: float = 1.75,
) -> tuple[tuple[tuple[datetime, float], ...], ...]:
    """Split a series when its time gap exceeds the usual sample interval."""
    return split_trend_segments(points, gap_multiplier=gap_multiplier)


def _condition_matches(value: float, condition: Condition) -> bool:
    threshold = float(condition.value)
    if condition.operator == ">":
        return value > threshold
    if condition.operator == ">=":
        return value >= threshold
    if condition.operator == "<":
        return value < threshold
    if condition.operator == "<=":
        return value <= threshold
    if condition.operator == "=":
        return value == threshold
    if condition.operator in {"!=", "<>"}:
        return value != threshold
    raise ValueError(f"Unsupported pre-process operator: {condition.operator}")


def filter_rows_by_preprocess_conditions(
    rows: Sequence[Sequence[object]],
    trigger_rows: Sequence[Sequence[object]],
    conditions: Sequence[PreprocessCondition],
) -> tuple[tuple[object, ...], ...]:
    """Keep output rows shortly after every configured prior condition match."""
    if not conditions:
        return tuple(tuple(row) for row in rows)
    trigger_identities = tuple(
        item.condition.identity for item in conditions
    )
    trigger_series = numeric_series(trigger_rows, trigger_identities)
    matching_times: list[tuple[datetime, ...]] = []
    for item in conditions:
        points = trigger_series.get(item.condition.identity.key, ())
        matching_times.append(
            tuple(
                timestamp
                for timestamp, value in points
                if _condition_matches(value, item.condition)
            )
        )

    eligibility: dict[datetime, bool] = {}
    output: list[tuple[object, ...]] = []
    for row in rows:
        if not row or not isinstance(row[0], datetime):
            continue
        timestamp = row[0]
        eligible = eligibility.get(timestamp)
        if eligible is None:
            eligible = True
            for item, timestamps in zip(conditions, matching_times):
                # Strictly prior keeps the trigger point itself out of the
                # analysis while the lower bound makes the lookback auditable.
                index = bisect_left(timestamps, timestamp) - 1
                if (
                    index < 0
                    or timestamps[index] < timestamp - item.lookback
                ):
                    eligible = False
                    break
            eligibility[timestamp] = eligible
        if eligible:
            output.append(tuple(row))
    return tuple(output)


def _linear_slope_per_hour(
    points: Sequence[tuple[datetime, float]],
) -> float | None:
    if len(points) < 2:
        return None
    origin = points[0][0]
    x_values = [
        (timestamp - origin).total_seconds() / 3600.0
        for timestamp, _value in points
    ]
    y_values = [value for _timestamp, value in points]
    x_mean = statistics.fmean(x_values)
    y_mean = statistics.fmean(y_values)
    denominator = sum((value - x_mean) ** 2 for value in x_values)
    if denominator <= 0:
        return None
    return sum(
        (x_value - x_mean) * (y_value - y_mean)
        for x_value, y_value in zip(x_values, y_values)
    ) / denominator


def _longest_gap(
    points: Sequence[tuple[datetime, float]],
) -> timedelta | None:
    unique_times = sorted({timestamp for timestamp, _value in points})
    if len(unique_times) < 2:
        return None
    return max(
        (
            later - earlier
            for earlier, later in zip(unique_times, unique_times[1:])
        ),
        default=None,
    )


def calculate_metrics(
    rows: Iterable[Sequence[object]],
    identities: Sequence[TagIdentity],
    window_start: datetime,
    window_end: datetime,
    *,
    reference_time: datetime | None = None,
) -> tuple[SeriesMetrics, ...]:
    return calculate_metrics_from_series(
        numeric_series(rows, identities),
        identities,
        window_start,
        window_end,
        reference_time=reference_time,
    )


def calculate_metrics_from_series(
    series: Mapping[
        tuple[str, str, str],
        Sequence[tuple[datetime, float]],
    ],
    identities: Sequence[TagIdentity],
    window_start: datetime,
    window_end: datetime,
    *,
    reference_time: datetime | None = None,
) -> tuple[SeriesMetrics, ...]:
    if window_end < window_start:
        raise ValueError("The analysis end must be on or after its start.")
    output: list[SeriesMetrics] = []
    for identity in identities:
        if not identity.numeric:
            continue
        points = [
            point
            for point in series.get(identity.key, ())
            if window_start <= point[0] <= window_end
        ]
        values = [value for _timestamp, value in points]
        before_values = (
            [
                value
                for timestamp, value in points
                if timestamp < reference_time
            ]
            if reference_time is not None
            else []
        )
        after_values = (
            [
                value
                for timestamp, value in points
                if timestamp >= reference_time
            ]
            if reference_time is not None
            else []
        )
        median = statistics.median(values) if values else None
        before_median = (
            statistics.median(before_values) if before_values else None
        )
        after_median = (
            statistics.median(after_values) if after_values else None
        )
        median_shift = (
            after_median - before_median
            if before_median is not None and after_median is not None
            else None
        )
        median_shift_percent = (
            median_shift / abs(before_median) * 100.0
            if median_shift is not None
            and before_median is not None
            and abs(before_median) > 1e-12
            else None
        )
        endpoint_time = points[-1][0] if points else None
        elapsed_origin = reference_time or window_start
        elapsed_to_endpoint = (
            endpoint_time - elapsed_origin
            if endpoint_time is not None and endpoint_time >= elapsed_origin
            else None
        )
        output.append(
            SeriesMetrics(
                identity=identity,
                samples=len(points),
                median=median,
                before_median=before_median,
                after_median=after_median,
                median_shift=median_shift,
                median_shift_percent=median_shift_percent,
                trend_per_hour=_linear_slope_per_hour(points),
                start_value=points[0][1] if points else None,
                endpoint_value=points[-1][1] if points else None,
                endpoint_time=endpoint_time,
                elapsed_to_endpoint=elapsed_to_endpoint,
                longest_gap=_longest_gap(points),
            )
        )
    return tuple(output)


def minmax_downsample(
    points: Sequence[tuple[datetime, float]],
    maximum_points: int,
) -> tuple[tuple[datetime, float], ...]:
    if maximum_points < 2:
        raise ValueError("At least two output points are required.")
    if len(points) <= maximum_points:
        return tuple(points)
    interior = points[1:-1]
    bucket_count = max(1, (maximum_points - 2) // 2)
    bucket_size = len(interior) / bucket_count
    chosen: list[tuple[datetime, float]] = [points[0]]
    for bucket_index in range(bucket_count):
        left = int(bucket_index * bucket_size)
        right = int((bucket_index + 1) * bucket_size)
        bucket = interior[left : max(left + 1, right)]
        if not bucket:
            continue
        low = min(bucket, key=lambda point: point[1])
        high = max(bucket, key=lambda point: point[1])
        if low[0] <= high[0]:
            chosen.extend((low, high) if low != high else (low,))
        else:
            chosen.extend((high, low))
    chosen.append(points[-1])
    unique = {point: None for point in chosen}
    return tuple(sorted(unique, key=lambda point: point[0]))[:maximum_points]


def downsample_rows(
    rows: Sequence[Sequence[object]],
    identities: Sequence[TagIdentity],
    *,
    maximum_points_per_series: int = 4000,
) -> tuple[tuple[object, ...], ...]:
    identity_by_key = {
        identity.key: identity for identity in identities if identity.numeric
    }
    grouped: dict[
        tuple[str, str, str],
        list[tuple[datetime, float, tuple[object, ...]]],
    ] = {key: [] for key in identity_by_key}
    for row in rows:
        if len(row) < 8 or not isinstance(row[0], datetime):
            continue
        key = (str(row[6]), str(row[7]), str(row[1]))
        if key not in grouped:
            continue
        try:
            value = float(str(row[2]).replace(",", "").strip())
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            identity = identity_by_key[key]
            timestamp = row[0]
            if (
                identity.source_kind == "historian"
                and historian_map_is_discrete(identity.map_name)
                and len(row) > 8
                and isinstance(row[8], datetime)
            ):
                timestamp = row[8]
            grouped[key].append((timestamp, value, tuple(row)))

    output: list[tuple[object, ...]] = []
    for identity in identities:
        points = sorted(grouped.get(identity.key, ()), key=lambda item: item[0])
        if len(points) <= maximum_points_per_series:
            output.extend(item[2] for item in points)
            continue
        paired = [(timestamp, value) for timestamp, value, _row in points]
        keep = set(minmax_downsample(paired, maximum_points_per_series))
        output.extend(
            row
            for timestamp, value, row in points
            if (timestamp, value) in keep
        )
    def output_timestamp(row: Sequence[object]) -> datetime:
        key = (str(row[6]), str(row[7]), str(row[1]))
        identity = identity_by_key.get(key)
        if (
            identity is not None
            and identity.source_kind == "historian"
            and historian_map_is_discrete(identity.map_name)
            and len(row) > 8
            and isinstance(row[8], datetime)
        ):
            return row[8]
        return row[0]

    output.sort(
        key=lambda row: (
            output_timestamp(row),
            str(row[1]),
            str(row[6]),
            str(row[7]),
        )
    )
    return tuple(output)


def series_in_window(
    rows: Iterable[Sequence[object]],
    identities: Sequence[TagIdentity],
    window_start: datetime,
    window_end: datetime,
) -> Mapping[tuple[str, str, str], tuple[tuple[datetime, float], ...]]:
    series = numeric_series(rows, identities)
    return {
        key: tuple(
            point
            for point in points
            if window_start <= point[0] <= window_end
        )
        for key, points in series.items()
    }
