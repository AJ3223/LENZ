from __future__ import annotations

import concurrent.futures
import copy
import hashlib
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable

from .runtime_settings import runtime_setting_int
from .telemetry import MetricsRegistry


class HistorianQueueFull(RuntimeError):
    pass


class HistorianCircuitOpen(RuntimeError):
    pass


@dataclass(frozen=True)
class HistorianCoordinatorConfig:
    max_concurrent: int
    max_entries: int
    max_bytes: int
    queue_timeout_seconds: int
    negative_ttl_seconds: int
    circuit_failure_threshold: int = 3
    circuit_open_seconds: int = 30


@dataclass
class _CacheEntry:
    expires_at: float
    payload: dict[str, Any]
    weight_bytes: int
    negative: bool


class HistorianRequestCoordinator:
    """Bounded cache, concurrency gate, and single-flight owner for historian reads."""

    def __init__(self, config: HistorianCoordinatorConfig) -> None:
        self.config = config
        self.metrics = MetricsRegistry(max_series=128)
        self._lock = threading.RLock()
        self._semaphore = threading.BoundedSemaphore(config.max_concurrent)
        self._cache: OrderedDict[str, _CacheEntry] = OrderedDict()
        self._cache_bytes = 0
        self._inflight: dict[str, concurrent.futures.Future[dict[str, Any]]] = {}
        self._active = 0
        self._queued = 0
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0

    def execute(
        self,
        key: str,
        loader: Callable[[], dict[str, Any]],
        *,
        success_ttl_seconds: int,
        wait_timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            self._purge_expired(now)
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                self.metrics.increment("historian.cache_hits", labels={"kind": "negative" if cached.negative else "success"})
                return copy.deepcopy(cached.payload)

            pending = self._inflight.get(key)
            if pending is None:
                pending = concurrent.futures.Future()
                self._inflight[key] = pending
                leader = True
                self.metrics.increment("historian.cache_misses")
            else:
                leader = False
                self.metrics.increment("historian.coalesced_waiters")

        timeout = max(1, int(wait_timeout_seconds or self.config.queue_timeout_seconds))
        if not leader:
            started = time.perf_counter()
            try:
                payload = pending.result(timeout=timeout)
            except concurrent.futures.TimeoutError as exc:
                self.metrics.increment("historian.coalesced_timeouts")
                raise HistorianQueueFull("Timed out waiting for the matching historian request to finish.") from exc
            self.metrics.observe("historian.coalesced_wait_ms", (time.perf_counter() - started) * 1000.0)
            return copy.deepcopy(payload)

        acquired = False
        try:
            with self._lock:
                if self._circuit_open_until > time.monotonic():
                    self.metrics.increment("historian.circuit_rejections")
                    raise HistorianCircuitOpen("Historian circuit is open after repeated backend failures; retry shortly.")
            with self._lock:
                self._queued += 1
                self._update_gauges()
            queued_at = time.perf_counter()
            acquired = self._semaphore.acquire(timeout=timeout)
            queue_wait_ms = (time.perf_counter() - queued_at) * 1000.0
            self.metrics.observe("historian.queue_wait_ms", queue_wait_ms)
            with self._lock:
                self._queued = max(0, self._queued - 1)
                if acquired:
                    self._active += 1
                self._update_gauges()
            if not acquired:
                self.metrics.increment("historian.queue_rejections")
                raise HistorianQueueFull("Historian capacity is busy; retry after an active read finishes.")

            started = time.perf_counter()
            payload = loader()
            self.metrics.observe("historian.backend_ms", (time.perf_counter() - started) * 1000.0)
            self.metrics.increment("historian.backend_calls")
            negative = not bool(payload.get("available"))
            ttl = self.config.negative_ttl_seconds if negative else max(0, int(success_ttl_seconds))
            if negative:
                self.metrics.increment("historian.backend_unavailable")
            self._record_backend_result(failed=negative)
            if ttl > 0:
                self._store_cache(key, payload, ttl_seconds=ttl, negative=negative)
            pending.set_result(copy.deepcopy(payload))
            return payload
        except Exception as exc:
            self.metrics.increment("historian.backend_errors", labels={"type": type(exc).__name__})
            if not isinstance(exc, (HistorianQueueFull, HistorianCircuitOpen)):
                self._record_backend_result(failed=True)
            if not pending.done():
                pending.set_exception(exc)
                # A leader with no followers would otherwise trigger Future's
                # unobserved-exception warning during garbage collection.
                try:
                    pending.exception(timeout=0)
                except Exception:  # noqa: BLE001
                    pass
            raise
        finally:
            with self._lock:
                self._inflight.pop(key, None)
                if acquired:
                    self._active = max(0, self._active - 1)
                self._update_gauges()
            if acquired:
                self._semaphore.release()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._purge_expired(time.monotonic())
            self._update_gauges()
            return {
                "config": {
                    "maxConcurrent": self.config.max_concurrent,
                    "maxEntries": self.config.max_entries,
                    "maxBytes": self.config.max_bytes,
                    "queueTimeoutSeconds": self.config.queue_timeout_seconds,
                    "negativeTtlSeconds": self.config.negative_ttl_seconds,
                    "circuitFailureThreshold": self.config.circuit_failure_threshold,
                    "circuitOpenSeconds": self.config.circuit_open_seconds,
                },
                "cache": {
                    "entries": len(self._cache),
                    "bytes": self._cache_bytes,
                    "inflight": len(self._inflight),
                    "active": self._active,
                    "queued": self._queued,
                    "circuitOpen": self._circuit_open_until > time.monotonic(),
                    "consecutiveFailures": self._consecutive_failures,
                },
                "metrics": self.metrics.snapshot(),
            }

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._cache_bytes = 0
            self.metrics.reset()
            self._consecutive_failures = 0
            self._circuit_open_until = 0.0
            self._update_gauges()

    def _store_cache(self, key: str, payload: dict[str, Any], *, ttl_seconds: int, negative: bool) -> None:
        stored = copy.deepcopy(payload)
        weight = _payload_weight(stored)
        if weight > self.config.max_bytes:
            self.metrics.increment("historian.cache_oversize_skips")
            return
        with self._lock:
            previous = self._cache.pop(key, None)
            if previous is not None:
                self._cache_bytes -= previous.weight_bytes
            self._cache[key] = _CacheEntry(
                expires_at=time.monotonic() + max(1, ttl_seconds),
                payload=stored,
                weight_bytes=weight,
                negative=negative,
            )
            self._cache_bytes += weight
            while len(self._cache) > self.config.max_entries or self._cache_bytes > self.config.max_bytes:
                _evicted_key, evicted = self._cache.popitem(last=False)
                self._cache_bytes -= evicted.weight_bytes
                self.metrics.increment("historian.cache_evictions")
            self._update_gauges()

    def _purge_expired(self, now: float) -> None:
        expired = [key for key, item in self._cache.items() if item.expires_at <= now]
        for key in expired:
            item = self._cache.pop(key)
            self._cache_bytes -= item.weight_bytes
            self.metrics.increment("historian.cache_expired")

    def _update_gauges(self) -> None:
        self.metrics.gauge("historian.cache_entries", len(self._cache))
        self.metrics.gauge("historian.cache_bytes", self._cache_bytes)
        self.metrics.gauge("historian.inflight", len(self._inflight))
        self.metrics.gauge("historian.active", self._active)
        self.metrics.gauge("historian.queued", self._queued)
        self.metrics.gauge("historian.circuit_open", 1 if self._circuit_open_until > time.monotonic() else 0)

    def _record_backend_result(self, *, failed: bool) -> None:
        with self._lock:
            if not failed:
                self._consecutive_failures = 0
                self._circuit_open_until = 0.0
                return
            self._consecutive_failures += 1
            if self._consecutive_failures >= max(1, self.config.circuit_failure_threshold):
                self._circuit_open_until = time.monotonic() + max(1, self.config.circuit_open_seconds)
                self.metrics.increment("historian.circuit_opened")


_COORDINATOR_LOCK = threading.Lock()
_COORDINATOR: HistorianRequestCoordinator | None = None
_COORDINATOR_CONFIG: HistorianCoordinatorConfig | None = None


def historian_request_key(payload: dict[str, Any]) -> str:
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def live_historian_coordinator() -> HistorianRequestCoordinator:
    global _COORDINATOR, _COORDINATOR_CONFIG
    config = _coordinator_config()
    with _COORDINATOR_LOCK:
        if _COORDINATOR is None or _COORDINATOR_CONFIG != config:
            _COORDINATOR = HistorianRequestCoordinator(config)
            _COORDINATOR_CONFIG = config
        return _COORDINATOR


def live_historian_metrics() -> dict[str, Any]:
    return live_historian_coordinator().snapshot()


def clear_live_historian_coordinator() -> None:
    live_historian_coordinator().clear()


def _coordinator_config() -> HistorianCoordinatorConfig:
    return HistorianCoordinatorConfig(
        max_concurrent=_bounded_setting("LENZ_IP21_MAX_CONCURRENT", 3, 1, 16),
        max_entries=_bounded_setting("LENZ_IP21_CACHE_MAX_ENTRIES", 128, 1, 4096),
        max_bytes=_bounded_setting("LENZ_IP21_CACHE_MAX_BYTES", 64 * 1024 * 1024, 1024 * 1024, 1024 * 1024 * 1024),
        queue_timeout_seconds=_bounded_setting("LENZ_IP21_QUEUE_TIMEOUT_SECONDS", 30, 1, 600),
        negative_ttl_seconds=_bounded_setting("LENZ_IP21_NEGATIVE_CACHE_TTL_SECONDS", 5, 0, 300),
        circuit_failure_threshold=_bounded_setting("LENZ_IP21_CIRCUIT_FAILURE_THRESHOLD", 3, 1, 20),
        circuit_open_seconds=_bounded_setting("LENZ_IP21_CIRCUIT_OPEN_SECONDS", 30, 1, 600),
    )


def _bounded_setting(name: str, default: int, lower: int, upper: int) -> int:
    return max(lower, min(upper, int(runtime_setting_int(name, default))))


def _payload_weight(payload: dict[str, Any]) -> int:
    try:
        return len(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"))
    except Exception:  # noqa: BLE001
        return 1024
