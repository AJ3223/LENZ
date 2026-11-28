from __future__ import annotations

import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable, Mapping


LabelKey = tuple[tuple[str, str], ...]


def _label_key(labels: Mapping[str, Any] | None = None) -> LabelKey:
    return tuple(sorted((str(key), str(value)) for key, value in (labels or {}).items()))


def _series_key(name: str, labels: Mapping[str, Any] | None = None) -> tuple[str, LabelKey]:
    return str(name), _label_key(labels)


@dataclass
class _Observation:
    count: int = 0
    total: float = 0.0
    minimum: float | None = None
    maximum: float | None = None
    last: float | None = None

    def add(self, value: float) -> None:
        self.count += 1
        self.total += value
        self.minimum = value if self.minimum is None else min(self.minimum, value)
        self.maximum = value if self.maximum is None else max(self.maximum, value)
        self.last = value

    def payload(self) -> dict[str, float | int | None]:
        return {
            "count": self.count,
            "total": round(self.total, 3),
            "average": round(self.total / self.count, 3) if self.count else None,
            "min": round(self.minimum, 3) if self.minimum is not None else None,
            "max": round(self.maximum, 3) if self.maximum is not None else None,
            "last": round(self.last, 3) if self.last is not None else None,
        }


class MetricsRegistry:
    """Small in-process metrics registry with bounded label cardinality.

    LENZ keeps this dependency-free so diagnostics remain available in
    the standalone runtime. Values are process-local by design.
    """

    def __init__(self, *, max_series: int = 512) -> None:
        self.max_series = max(32, int(max_series))
        self.started_monotonic = time.monotonic()
        self._lock = threading.RLock()
        self._counters: dict[tuple[str, LabelKey], float] = defaultdict(float)
        self._observations: dict[tuple[str, LabelKey], _Observation] = {}
        self._gauges: dict[tuple[str, LabelKey], float] = {}
        self._dropped_series = 0

    def increment(self, name: str, value: float = 1.0, *, labels: Mapping[str, Any] | None = None) -> None:
        key = _series_key(name, labels)
        with self._lock:
            if key not in self._counters and not self._admit_series(key):
                return
            self._counters[key] += float(value)

    def observe(self, name: str, value: float, *, labels: Mapping[str, Any] | None = None) -> None:
        key = _series_key(name, labels)
        with self._lock:
            observation = self._observations.get(key)
            if observation is None:
                if not self._admit_series(key):
                    return
                observation = _Observation()
                self._observations[key] = observation
            observation.add(float(value))

    def gauge(self, name: str, value: float, *, labels: Mapping[str, Any] | None = None) -> None:
        key = _series_key(name, labels)
        with self._lock:
            if key not in self._gauges and not self._admit_series(key):
                return
            self._gauges[key] = float(value)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "uptimeSeconds": round(max(0.0, time.monotonic() - self.started_monotonic), 3),
                "seriesCount": self._series_count(),
                "droppedSeries": self._dropped_series,
                "counters": _group_series(self._counters.items(), lambda value: round(value, 3)),
                "observations": _group_series(self._observations.items(), lambda value: value.payload()),
                "gauges": _group_series(self._gauges.items(), lambda value: round(value, 3)),
            }

    def reset(self) -> None:
        with self._lock:
            self.started_monotonic = time.monotonic()
            self._counters.clear()
            self._observations.clear()
            self._gauges.clear()
            self._dropped_series = 0

    def _series_count(self) -> int:
        return len(set(self._counters) | set(self._observations) | set(self._gauges))

    def _admit_series(self, key: tuple[str, LabelKey]) -> bool:
        if key in self._counters or key in self._observations or key in self._gauges:
            return True
        if self._series_count() < self.max_series:
            return True
        self._dropped_series += 1
        return False


class InstrumentedRLock:
    """Drop-in RLock wrapper that records contention without exposing SQL/data."""

    def __init__(self, metrics: MetricsRegistry, *, metric_prefix: str) -> None:
        self._lock = threading.RLock()
        self._metrics = metrics
        self._metric_prefix = str(metric_prefix).strip(".")

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        started = time.perf_counter()
        if timeout == -1:
            acquired = self._lock.acquire(blocking)
        else:
            acquired = self._lock.acquire(blocking, timeout)
        wait_ms = (time.perf_counter() - started) * 1000.0
        if acquired:
            self._metrics.increment(f"{self._metric_prefix}.lock_acquires")
            self._metrics.observe(f"{self._metric_prefix}.lock_wait_ms", wait_ms)
            if wait_ms >= 1.0:
                self._metrics.increment(f"{self._metric_prefix}.lock_contended")
        return acquired

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> InstrumentedRLock:
        self.acquire()
        return self

    def __exit__(self, _exc_type: object, _exc: object, _traceback: object) -> None:
        self.release()


def _group_series(
    items: Iterable[tuple[tuple[str, LabelKey], Any]],
    value_payload,
) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (name, label_key), value in sorted(items, key=lambda item: item[0]):
        grouped[name].append({
            "labels": {key: label for key, label in label_key},
            "value": value_payload(value),
        })
    return dict(grouped)
