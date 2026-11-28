from __future__ import annotations

import atexit
import json
import queue
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from .telemetry import MetricsRegistry


_SIDECAR_TAIL_MARKER = "$raw = [Console]::In.ReadToEnd()"


def build_live_historian_sidecar_script() -> str:
    """Convert the one-shot bridge into a newline-framed persistent worker."""

    from .live_historian import build_live_historian_script

    one_shot = build_live_historian_script()
    if _SIDECAR_TAIL_MARKER not in one_shot:
        raise RuntimeError("Live historian bridge script is missing its expected input boundary.")
    helpers = one_shot.split(_SIDECAR_TAIL_MARKER, 1)[0].rstrip()
    return helpers + r'''

Add-Type -AssemblyName System.Data
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$connection = $null
$activeConnectionString = ""
try {
  while (($raw = [Console]::In.ReadLine()) -ne $null) {
    if ([string]::IsNullOrWhiteSpace($raw)) { continue }
    try {
      $payload = $raw | ConvertFrom-Json
      $requestedConnectionString = [string]$payload.connectionString
      if ($null -eq $connection -or $connection.State -ne [System.Data.ConnectionState]::Open -or $activeConnectionString -ne $requestedConnectionString) {
        if ($null -ne $connection) {
          try { $connection.Close() } catch {}
          $connection.Dispose()
        }
        $connection = New-Object System.Data.Odbc.OdbcConnection($requestedConnectionString)
        $connection.Open()
        $activeConnectionString = $requestedConnectionString
        $script:MapDefinitionCache = @{}
        $script:ColumnNameCache = @{}
      }
      $out = New-Object System.Collections.Generic.List[object]
      $mapGroups = @($payload.tags | Group-Object -Property map)
      foreach ($mapGroup in $mapGroups) {
        foreach ($tag in $mapGroup.Group) {
          try {
            $out.Add((Read-HistoryForTag -Connection $connection -Tag $tag -WindowMinutes ([int]$payload.windowMinutes) -MaxRows ([int]$payload.maxRowsPerTag) -MaxSeriesRows ([int]$payload.maxSeriesRowsPerTag) -MaxTransitionRows ([int]$payload.maxTransitionRowsPerTag) -SampleSeconds ([int]$payload.sampleSeconds) -Start ([string]$payload.start) -End ([string]$payload.end) -IncludeSeries ([bool]$payload.includeSeries) -LatestOnly ([bool]$payload.latestOnly)))
          } catch {
            $out.Add((New-FailedTagResult -Tag $tag -Table "" -MapSource "unavailable" -Message $_.Exception.Message -WindowMinutes ([int]$payload.windowMinutes) -SampleSeconds ([int]$payload.sampleSeconds)))
          }
        }
      }
      [Console]::Out.WriteLine(($out | ConvertTo-Json -Depth 8 -Compress))
      [Console]::Out.Flush()
    } catch {
      $failure = [pscustomobject]@{ sidecar_error = [string]$_.Exception.Message }
      [Console]::Out.WriteLine(($failure | ConvertTo-Json -Compress))
      [Console]::Out.Flush()
      if ($null -ne $connection -and $connection.State -ne [System.Data.ConnectionState]::Open) {
        try { $connection.Dispose() } catch {}
        $connection = $null
        $activeConnectionString = ""
      }
    }
  }
} finally {
  if ($null -ne $connection) {
    try { $connection.Close() } catch {}
    $connection.Dispose()
  }
}
'''.strip()


class _PowerShellSidecarWorker:
    def __init__(self, command_prefix: tuple[str, ...], script: str, metrics: MetricsRegistry, worker_id: int) -> None:
        self.command_prefix = command_prefix
        self.script = script
        self.metrics = metrics
        self.worker_id = worker_id
        self._lock = threading.Lock()
        self._process: subprocess.Popen[str] | None = None
        self._stdout: queue.Queue[str | None] = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=20)

    def request(self, payload: dict[str, Any], *, timeout_seconds: int) -> Any:
        with self._lock:
            self._ensure_started()
            process = self._process
            if process is None or process.stdin is None:
                raise OSError("Persistent Aspen historian worker is unavailable.")
            started = time.perf_counter()
            try:
                process.stdin.write(json.dumps(payload, separators=(",", ":"), default=str) + "\n")
                process.stdin.flush()
                line = self._stdout.get(timeout=max(1, timeout_seconds))
            except queue.Empty as exc:
                self.metrics.increment("historian.sidecar_timeouts", labels={"worker": self.worker_id})
                self.stop()
                raise TimeoutError(f"Persistent Aspen historian worker timed out after {timeout_seconds} seconds.") from exc
            except (BrokenPipeError, OSError):
                self.stop()
                raise
            self.metrics.observe(
                "historian.sidecar_exchange_ms",
                (time.perf_counter() - started) * 1000.0,
                labels={"worker": self.worker_id},
            )
            if line is None:
                detail = self._stderr[-1] if self._stderr else "worker exited without a response"
                self.stop()
                raise OSError(f"Persistent Aspen historian worker stopped: {detail}")
            raw = json.loads(line)
            if isinstance(raw, dict) and raw.get("sidecar_error"):
                raise RuntimeError(str(raw["sidecar_error"]))
            return raw

    def stop(self) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        try:
            if process.stdin:
                process.stdin.close()
        except OSError:
            pass
        try:
            process.terminate()
            process.wait(timeout=2)
        except Exception:  # noqa: BLE001
            try:
                process.kill()
            except OSError:
                pass
        self.metrics.increment("historian.sidecar_stops", labels={"worker": self.worker_id})

    def _ensure_started(self) -> None:
        if self._process is not None and self._process.poll() is None:
            return
        self.stop()
        self._stdout = queue.Queue()
        self._stderr.clear()
        command = [*self.command_prefix, "-Command", self.script]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
        threading.Thread(target=self._read_stdout, args=(self._process,), daemon=True).start()
        threading.Thread(target=self._read_stderr, args=(self._process,), daemon=True).start()
        self.metrics.increment("historian.sidecar_starts", labels={"worker": self.worker_id})

    def _read_stdout(self, process: subprocess.Popen[str]) -> None:
        if process.stdout is None:
            self._stdout.put(None)
            return
        try:
            for line in process.stdout:
                clean = line.strip()
                if clean:
                    self._stdout.put(clean)
        finally:
            self._stdout.put(None)

    def _read_stderr(self, process: subprocess.Popen[str]) -> None:
        if process.stderr is None:
            return
        for line in process.stderr:
            clean = line.strip()
            if clean:
                self._stderr.append(clean)


class LiveHistorianSidecarPool:
    def __init__(self, *, powershell: Path, pool_size: int) -> None:
        self.metrics = MetricsRegistry(max_series=128)
        script = build_live_historian_sidecar_script()
        prefix = (str(powershell), "-NoProfile", "-ExecutionPolicy", "Bypass")
        self._workers = [
            _PowerShellSidecarWorker(prefix, script, self.metrics, worker_id=index + 1)
            for index in range(max(1, pool_size))
        ]
        self._available: queue.Queue[_PowerShellSidecarWorker] = queue.Queue()
        for worker in self._workers:
            self._available.put(worker)

    def request(self, payload: dict[str, Any], *, timeout_seconds: int) -> Any:
        started = time.perf_counter()
        try:
            worker = self._available.get(timeout=max(1, timeout_seconds))
        except queue.Empty as exc:
            self.metrics.increment("historian.sidecar_pool_rejections")
            raise TimeoutError("Persistent Aspen historian worker pool is busy.") from exc
        self.metrics.observe("historian.sidecar_pool_wait_ms", (time.perf_counter() - started) * 1000.0)
        try:
            return worker.request(payload, timeout_seconds=timeout_seconds)
        finally:
            self._available.put(worker)

    def snapshot(self) -> dict[str, Any]:
        return {
            "poolSize": len(self._workers),
            "availableWorkers": self._available.qsize(),
            "metrics": self.metrics.snapshot(),
        }

    def shutdown(self) -> None:
        for worker in self._workers:
            worker.stop()


_POOL_LOCK = threading.Lock()
_POOL: LiveHistorianSidecarPool | None = None
_POOL_SIGNATURE: tuple[str, int] | None = None


def sidecar_request(*, powershell: Path, pool_size: int, payload: dict[str, Any], timeout_seconds: int) -> Any:
    return _sidecar_pool(powershell=powershell, pool_size=pool_size).request(payload, timeout_seconds=timeout_seconds)


def sidecar_metrics() -> dict[str, Any]:
    with _POOL_LOCK:
        return _POOL.snapshot() if _POOL is not None else {"poolSize": 0, "availableWorkers": 0, "metrics": {}}


def shutdown_sidecar_pool() -> None:
    global _POOL, _POOL_SIGNATURE
    with _POOL_LOCK:
        pool = _POOL
        _POOL = None
        _POOL_SIGNATURE = None
    if pool is not None:
        pool.shutdown()


def _sidecar_pool(*, powershell: Path, pool_size: int) -> LiveHistorianSidecarPool:
    global _POOL, _POOL_SIGNATURE
    signature = (str(powershell.resolve()), max(1, int(pool_size)))
    previous: LiveHistorianSidecarPool | None = None
    with _POOL_LOCK:
        if _POOL is None or _POOL_SIGNATURE != signature:
            previous = _POOL
            _POOL = LiveHistorianSidecarPool(powershell=powershell, pool_size=signature[1])
            _POOL_SIGNATURE = signature
        pool = _POOL
    if previous is not None:
        previous.shutdown()
    return pool


atexit.register(shutdown_sidecar_pool)
