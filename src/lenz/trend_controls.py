from __future__ import annotations

from collections import deque
from datetime import datetime
import math
import re
import statistics
import tkinter as tk
from tkinter import ttk
from typing import Callable, Iterable, Sequence


DEFAULT_TREND_INTERVAL_SECONDS = 60
MIN_TREND_INTERVAL_SECONDS = 1
MAX_TREND_INTERVAL_SECONDS = 365 * 24 * 60 * 60
TREND_INTERVAL_OPTIONS: tuple[tuple[str, int], ...] = (
    ("1 minute", 60),
    ("5 minutes", 5 * 60),
    ("15 minutes", 15 * 60),
    ("30 minutes", 30 * 60),
    ("1 hour", 60 * 60),
    ("4 hours", 4 * 60 * 60),
    ("12 hours", 12 * 60 * 60),
    ("1 day", 24 * 60 * 60),
)
TREND_INTERVAL_LABELS = tuple(label for label, _seconds in TREND_INTERVAL_OPTIONS)
_TREND_INTERVAL_BY_CASEFOLD_LABEL = {
    label.casefold(): seconds for label, seconds in TREND_INTERVAL_OPTIONS
}
_TREND_INTERVAL_BY_SECONDS = {
    seconds: label for label, seconds in TREND_INTERVAL_OPTIONS
}
_DURATION_PATTERN = re.compile(
    r"^\s*(?P<amount>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h|days?|d)\s*$",
    re.IGNORECASE,
)
_DURATION_UNIT_SECONDS = {
    "s": 1,
    "sec": 1,
    "secs": 1,
    "second": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "mins": 60,
    "minute": 60,
    "minutes": 60,
    "h": 60 * 60,
    "hr": 60 * 60,
    "hrs": 60 * 60,
    "hour": 60 * 60,
    "hours": 60 * 60,
    "d": 24 * 60 * 60,
    "day": 24 * 60 * 60,
    "days": 24 * 60 * 60,
}


def _interval_error(value: object) -> ValueError:
    return ValueError(
        f"Invalid trend interval {value!r}. Enter 1 second through 365 days, "
        "for example '90 seconds', '10 minutes', or '2 hours'."
    )


def trend_interval_seconds(value: object) -> int:
    """Resolve a preset or custom duration into whole seconds."""
    if isinstance(value, str):
        cleaned = value.strip()
        preset = _TREND_INTERVAL_BY_CASEFOLD_LABEL.get(cleaned.casefold())
        if preset is not None:
            return preset
        duration_match = _DURATION_PATTERN.fullmatch(cleaned)
        if duration_match is not None:
            amount = float(duration_match.group("amount"))
            unit_seconds = _DURATION_UNIT_SECONDS[
                duration_match.group("unit").casefold()
            ]
            raw_seconds = amount * unit_seconds
            if not raw_seconds.is_integer():
                raise _interval_error(value)
            value = int(raw_seconds)
        else:
            try:
                value = int(cleaned)
            except ValueError as exc:
                raise _interval_error(value) from exc
    if isinstance(value, bool):
        raise _interval_error(value)
    try:
        seconds = int(value)
    except (TypeError, ValueError) as exc:
        raise _interval_error(value) from exc
    try:
        if float(value) != seconds:
            raise _interval_error(value)
    except (TypeError, ValueError) as exc:
        raise _interval_error(value) from exc
    if not MIN_TREND_INTERVAL_SECONDS <= seconds <= MAX_TREND_INTERVAL_SECONDS:
        raise _interval_error(value)
    return seconds


def trend_interval_label(seconds: object) -> str:
    resolved = trend_interval_seconds(seconds)
    preset = _TREND_INTERVAL_BY_SECONDS.get(resolved)
    if preset is not None:
        return preset
    for divisor, singular, plural in (
        (24 * 60 * 60, "day", "days"),
        (60 * 60, "hour", "hours"),
        (60, "minute", "minutes"),
        (1, "second", "seconds"),
    ):
        if resolved % divisor == 0:
            amount = resolved // divisor
            return f"{amount} {singular if amount == 1 else plural}"
    raise AssertionError("A whole-second interval must have a display label.")


def build_trend_interval_selector(
    parent: tk.Misc,
    variable: tk.StringVar,
    command: Callable[[], None] | None = None,
    *,
    label: str = "Data interval",
    width: int = 12,
) -> ttk.Combobox:
    """Build the shared preset-or-custom interval selector for every trend."""
    ttk.Label(parent, text=label).pack(side="left")
    selector = ttk.Combobox(
        parent,
        textvariable=variable,
        values=TREND_INTERVAL_LABELS,
        state="normal",
        width=max(width, 15),
    )
    selector.pack(side="left", padx=(5, 0))
    try:
        last_committed_seconds = [trend_interval_seconds(variable.get())]
    except ValueError:
        last_committed_seconds = [DEFAULT_TREND_INTERVAL_SECONDS]

    def commit_interval(_event: object = None) -> None:
        try:
            seconds = trend_interval_seconds(variable.get())
        except ValueError:
            return
        variable.set(trend_interval_label(seconds))
        if seconds == last_committed_seconds[0]:
            return
        last_committed_seconds[0] = seconds
        if command is not None:
            command()

    selector.bind("<<ComboboxSelected>>", commit_interval)
    selector.bind("<Return>", commit_interval)
    selector.bind("<FocusOut>", commit_interval)
    return selector


def rolling_average_points(
    points: Sequence[tuple[datetime, float]],
    window: int,
) -> list[tuple[datetime, float]]:
    """Return a finite-value trailing average without hiding timestamps."""
    if window <= 1:
        return [
            (timestamp, float(value))
            for timestamp, value in points
            if math.isfinite(float(value))
        ]
    values: deque[float] = deque()
    running_total = 0.0
    averaged: list[tuple[datetime, float]] = []
    for timestamp, raw_value in points:
        value = float(raw_value)
        if not math.isfinite(value):
            values.clear()
            running_total = 0.0
            averaged.append((timestamp, math.nan))
            continue
        values.append(value)
        running_total += value
        if len(values) > window:
            running_total -= values.popleft()
        averaged.append((timestamp, running_total / len(values)))
    return averaged


def rolling_average_values(
    values: Iterable[float],
    window: int,
) -> list[float]:
    """Return a trailing average and retain non-finite values as chart gaps."""
    points = [
        (datetime.min, float(value))
        for value in values
    ]
    return [value for _timestamp, value in rolling_average_points(points, window)]


def split_trend_segments(
    points: Sequence[tuple[datetime, float]],
    *,
    gap_multiplier: float = 1.75,
) -> tuple[tuple[tuple[datetime, float], ...], ...]:
    """Split a trend where its timestamp gap exceeds its usual cadence."""
    ordered = tuple(points)
    if len(ordered) < 3:
        return (ordered,) if ordered else ()
    if gap_multiplier <= 1:
        raise ValueError("The discontinuity multiplier must be greater than one.")
    intervals = sorted(
        (right[0] - left[0]).total_seconds()
        for left, right in zip(ordered, ordered[1:])
        if right[0] > left[0]
    )
    if not intervals:
        return (ordered,)
    lower_half = intervals[: max(1, (len(intervals) + 1) // 2)]
    gap_threshold = statistics.median(lower_half) * gap_multiplier
    segments: list[list[tuple[datetime, float]]] = [[ordered[0]]]
    for previous, point in zip(ordered, ordered[1:]):
        if (point[0] - previous[0]).total_seconds() > gap_threshold:
            segments.append([])
        segments[-1].append(point)
    return tuple(tuple(segment) for segment in segments if segment)
