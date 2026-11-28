from __future__ import annotations

import atexit
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .historian_sidecar import _PowerShellSidecarWorker
from .telemetry import MetricsRegistry


def build_process_data_sidecar_script() -> str:
    return r'''
$ErrorActionPreference = "Stop"
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$dataSources = $null
$connected = @{}

function ConvertTo-ProcessDataLocalTime {
  param([string]$Value, [datetime]$Fallback)
  if ([string]::IsNullOrWhiteSpace($Value)) { return $Fallback }
  # Browser/API timestamps are ISO instants (normally UTC). Aspen Process Data
  # COM expects a wall-clock DateTime in the historian host's local timezone.
  $local = [datetimeoffset]::Parse(
    $Value,
    [System.Globalization.CultureInfo]::InvariantCulture,
    [System.Globalization.DateTimeStyles]::AllowWhiteSpaces
  ).LocalDateTime
  # COM DATE has no timezone. Mark the converted plant-local wall clock as
  # Unspecified so interop does not convert it back to UTC while marshaling.
  return [datetime]::SpecifyKind($local, [System.DateTimeKind]::Unspecified)
}

function Get-ProcessDataSource {
  param([string]$Name)
  try { return $dataSources.Item($Name) } catch {}
  for ($index = 1; $index -le $dataSources.Count; $index++) {
    $candidate = $dataSources.Item($index)
    if ([string]$candidate.Name -ieq $Name) { return $candidate }
  }
  throw "Aspen Process Data source is not configured: $Name"
}

function Connect-ProcessDataSource {
  param([string]$Name)
  $source = Get-ProcessDataSource -Name $Name
  $key = $Name.Trim().ToUpperInvariant()
  if (-not $connected.ContainsKey($key)) {
    $source.Connect()
    if ([string]$source.StatusString -notmatch 'Connected') {
      throw "Aspen Process Data source $Name did not connect: $([string]$source.ErrorString)"
    }
    $connected[$key] = $true
  }
  return $source
}

function New-ProcessDataFailure {
  param([object]$Tag, [string]$Message, [int]$WindowMinutes, [int]$SampleSeconds)
  return [pscustomobject]@{
    id = [string]$Tag.id
    server = [string]$Tag.server
    map = [string]$Tag.map
    tag = [string]$Tag.tag
    table = "PROCESS_DATA"
    map_source = "Aspen Process Data"
    value_column = "VALUE"
    time_column = "TIME"
    latest_ts = $null
    latest_value = $null
    window_minutes = $WindowMinutes
    sample_seconds = [Math]::Max(10, $SampleSeconds)
    series_kind = $(if ([string]$Tag.map -match 'DISC') { "discrete" } else { "analog" })
    window_rows = 0
    lag_minutes = $null
    error = [string]$Message
    series = @()
  }
}

function Configure-ProcessDataTag {
  param(
    [object]$Source,
    [object]$RequestTag,
    [datetime]$BeginTime,
    [datetime]$EndTime,
    [int]$SampleSeconds,
    [int]$MaxSeriesRows,
    [int]$MaxTransitionRows,
    [bool]$IncludeSeries,
    [bool]$LatestOnly
  )
  $tag = $Source.Tags.Add([string]$RequestTag.tag)
  $tag.SetMap([string]$RequestTag.map)
  $query = $tag.History.Query
  $isDiscrete = [string]$RequestTag.map -match 'DISC'
  $query.Type = $(if ($isDiscrete) { 0 } else { 1 })
  $query.BeginTime = $(if ($LatestOnly) { $EndTime.AddMinutes(-2) } else { $BeginTime })
  $query.EndTime = $EndTime
  $query.MaxPoints = $(if ($isDiscrete) { [Math]::Max(2, $MaxTransitionRows) } elseif ($LatestOnly) { 2 } else { [Math]::Max(2, $MaxSeriesRows + 2) })
  if (($SampleSeconds % 60) -eq 0) {
    $query.Period = [Math]::Max(1, [int]($SampleSeconds / 60))
    $query.PeriodUnits = 2
  } else {
    $query.Period = [Math]::Max(10, $SampleSeconds)
    $query.PeriodUnits = 3
  }
  $query.Stepped = $isDiscrete
  $query.Outsiders = $true
  $query.Extrapolate = $false
  return $tag
}

function Convert-ProcessDataResult {
  param(
    [object]$RequestTag,
    [object]$Tag,
    [datetime]$BeginTime,
    [datetime]$EndTime,
    [int]$WindowMinutes,
    [int]$SampleSeconds,
    [bool]$IncludeSeries
  )
  $isDiscrete = [string]$RequestTag.map -match 'DISC'
  $series = New-Object System.Collections.Generic.List[object]
  $seed = $null
  $latestTime = $null
  $latestTimeUtc = $null
  $latestValue = $null
  $samples = $Tag.History.Samples
  for ($index = 1; $index -le $samples.Count; $index++) {
    $sample = $samples.Item($index)
    $sampleTime = [datetime]$sample.Time
    $sampleTimeUtc = $null
    try {
      if ($null -ne $sample.TimeUTC) {
        $sampleTimeUtc = [DateTime]::SpecifyKind([datetime]$sample.TimeUTC, [DateTimeKind]::Utc)
      }
    } catch {
      $sampleTimeUtc = $null
    }
    if ($null -eq $sampleTimeUtc) {
      $sampleTimeUtc = [TimeZoneInfo]::ConvertTimeToUtc($sampleTime)
    }
    if ($sampleTime -lt $BeginTime) {
      if ($isDiscrete) { $seed = $sample.Value }
      continue
    }
    if ($sampleTime -gt $EndTime) { continue }
    $latestTime = $sampleTime
    $latestTimeUtc = $sampleTimeUtc
    $latestValue = $sample.Value
    if ($IncludeSeries) {
      $series.Add([pscustomobject]@{
        ts = $sampleTimeUtc.ToString("yyyy-MM-ddTHH:mm:ss.fff'Z'", [System.Globalization.CultureInfo]::InvariantCulture)
        value = $sample.Value
      })
    }
  }
  if ($IncludeSeries -and $isDiscrete -and $null -ne $seed) {
    $seedPoint = [pscustomobject]@{
      ts = ([TimeZoneInfo]::ConvertTimeToUtc($BeginTime)).ToString("yyyy-MM-ddTHH:mm:ss.fff'Z'", [System.Globalization.CultureInfo]::InvariantCulture)
      value = $seed
    }
    $seeded = New-Object System.Collections.Generic.List[object]
    $seeded.Add($seedPoint)
    foreach ($point in $series) { $seeded.Add($point) }
    $series = $seeded
  }
  $lagMinutes = $null
  if ($null -ne $latestTime) {
    $lagMinutes = [Math]::Round(((Get-Date) - $latestTime).TotalMinutes, 3)
  }
  return [pscustomobject]@{
    id = [string]$RequestTag.id
    server = [string]$RequestTag.server
    map = [string]$RequestTag.map
    tag = [string]$RequestTag.tag
    table = "PROCESS_DATA"
    map_source = "Aspen Process Data"
    value_column = "VALUE"
    time_column = "TIME"
    latest_ts = $(if ($null -ne $latestTimeUtc) { $latestTimeUtc.ToString("yyyy-MM-ddTHH:mm:ss.fff'Z'", [System.Globalization.CultureInfo]::InvariantCulture) } else { $null })
    latest_value = $latestValue
    window_minutes = $WindowMinutes
    sample_seconds = [Math]::Max(10, $SampleSeconds)
    series_kind = $(if ($isDiscrete) { "discrete" } else { "analog" })
    window_rows = $series.Count
    lag_minutes = $lagMinutes
    series = $series.ToArray()
  }
}

try {
  $dataSources = New-Object -ComObject AtProcessData.DataSources
  while (($raw = [Console]::In.ReadLine()) -ne $null) {
    if ([string]::IsNullOrWhiteSpace($raw)) { continue }
    try {
      $payload = $raw | ConvertFrom-Json
      if ([bool]$payload.warm) {
        foreach ($server in @($payload.servers)) {
          if (-not [string]::IsNullOrWhiteSpace([string]$server)) {
            [void](Connect-ProcessDataSource -Name ([string]$server))
          }
        }
        [Console]::Out.WriteLine('{"warmed":true}')
        [Console]::Out.Flush()
        continue
      }

      $endTime = ConvertTo-ProcessDataLocalTime -Value ([string]$payload.end) -Fallback (Get-Date)
      $fallbackBeginTime = $endTime.AddMinutes(-1 * [int]$payload.windowMinutes)
      $beginTime = ConvertTo-ProcessDataLocalTime -Value ([string]$payload.start) -Fallback $fallbackBeginTime
      $out = New-Object System.Collections.Generic.List[object]

      foreach ($serverGroup in @($payload.tags | Group-Object -Property server)) {
        $source = $null
        try {
          $source = Connect-ProcessDataSource -Name ([string]$serverGroup.Name)
        } catch {
          foreach ($requestTag in $serverGroup.Group) {
            $out.Add((New-ProcessDataFailure -Tag $requestTag -Message $_.Exception.Message -WindowMinutes ([int]$payload.windowMinutes) -SampleSeconds ([int]$payload.sampleSeconds)))
          }
          continue
        }

        $pending = @($serverGroup.Group)
        while ($pending.Count -gt 0) {
          $selected = New-Object System.Collections.Generic.List[object]
          $deferred = New-Object System.Collections.Generic.List[object]
          $usedNames = @{}
          foreach ($requestTag in $pending) {
            $nameKey = ([string]$requestTag.tag).Trim().ToUpperInvariant()
            if ($usedNames.ContainsKey($nameKey)) { $deferred.Add($requestTag) } else { $usedNames[$nameKey] = $true; $selected.Add($requestTag) }
          }

          try { $source.Tags.RemoveAll() } catch {}
          $bindings = @{}
          foreach ($requestTag in $selected) {
            try {
              $bindings[[string]$requestTag.id] = Configure-ProcessDataTag -Source $source -RequestTag $requestTag -BeginTime $beginTime -EndTime $endTime -SampleSeconds ([int]$payload.sampleSeconds) -MaxSeriesRows ([int]$payload.maxSeriesRowsPerTag) -MaxTransitionRows ([int]$payload.maxTransitionRowsPerTag) -IncludeSeries ([bool]$payload.includeSeries) -LatestOnly ([bool]$payload.latestOnly)
            } catch {
              $out.Add((New-ProcessDataFailure -Tag $requestTag -Message $_.Exception.Message -WindowMinutes ([int]$payload.windowMinutes) -SampleSeconds ([int]$payload.sampleSeconds)))
            }
          }
          if ($bindings.Count -gt 0) {
            try {
              $source.ReadHistory($false)
              foreach ($requestTag in $selected) {
                $tag = $bindings[[string]$requestTag.id]
                if ($null -eq $tag) { continue }
                try {
                  $out.Add((Convert-ProcessDataResult -RequestTag $requestTag -Tag $tag -BeginTime $beginTime -EndTime $endTime -WindowMinutes ([int]$payload.windowMinutes) -SampleSeconds ([int]$payload.sampleSeconds) -IncludeSeries ([bool]$payload.includeSeries)))
                } catch {
                  $out.Add((New-ProcessDataFailure -Tag $requestTag -Message $_.Exception.Message -WindowMinutes ([int]$payload.windowMinutes) -SampleSeconds ([int]$payload.sampleSeconds)))
                }
              }
            } catch {
              foreach ($requestTag in $selected) {
                if ($null -ne $bindings[[string]$requestTag.id]) {
                  $out.Add((New-ProcessDataFailure -Tag $requestTag -Message $_.Exception.Message -WindowMinutes ([int]$payload.windowMinutes) -SampleSeconds ([int]$payload.sampleSeconds)))
                }
              }
            }
          }
          $pending = $deferred.ToArray()
        }
        try { $source.Tags.RemoveAll() } catch {}
      }
      [Console]::Out.WriteLine((ConvertTo-Json -InputObject @($out.ToArray()) -Depth 8 -Compress))
      [Console]::Out.Flush()
    } catch {
      $failure = [pscustomobject]@{ sidecar_error = [string]$_.Exception.Message }
      [Console]::Out.WriteLine(($failure | ConvertTo-Json -Compress))
      [Console]::Out.Flush()
    }
  }
} finally {
  if ($null -ne $dataSources) {
    try { [void][System.Runtime.InteropServices.Marshal]::FinalReleaseComObject($dataSources) } catch {}
  }
}
'''.strip()


class ProcessDataSidecar:
    def __init__(self, *, powershell: Path, pool_size: int = 2) -> None:
        self.metrics = MetricsRegistry(max_series=128)
        prefix = (str(powershell), "-NoProfile", "-ExecutionPolicy", "Bypass")
        self.pool_size = max(1, min(4, int(pool_size or 1)))
        script = build_process_data_sidecar_script()
        self.workers = [
            _PowerShellSidecarWorker(prefix, script, self.metrics, worker_id=index + 1)
            for index in range(self.pool_size)
        ]
        self.executor = ThreadPoolExecutor(
            max_workers=self.pool_size,
            thread_name_prefix="lenz-process-data",
        )
        self.cache_lock = threading.Lock()
        self.cache: OrderedDict[tuple[Any, ...], tuple[float, dict[str, Any]]] = OrderedDict()

    def request(self, payload: dict[str, Any], *, timeout_seconds: int) -> Any:
        if payload.get("warm"):
            futures = [
                self.executor.submit(worker.request, payload, timeout_seconds=timeout_seconds)
                for worker in self.workers
            ]
            results = [future.result() for future in futures]
            return results[0] if results else {"warmed": True}

        tags = [item for item in payload.get("tags") or [] if isinstance(item, dict)]
        if not tags:
            return []
        ttl_seconds = max(0, int(payload.get("cacheTtlSeconds") or 0))
        now = time.monotonic()
        cached_by_id: dict[str, dict[str, Any]] = {}
        missing: list[dict[str, Any]] = []
        with self.cache_lock:
            self._evict_cache(now)
            for tag in tags:
                key = self._cache_key(payload, tag)
                cached = self.cache.get(key)
                if ttl_seconds > 0 and cached is not None and now - cached[0] <= ttl_seconds:
                    self.cache.move_to_end(key)
                    cached_by_id[str(tag.get("id") or "")] = cached[1]
                else:
                    missing.append(tag)
        if not missing:
            return [cached_by_id[str(tag.get("id") or "")] for tag in tags]

        active_workers = min(len(missing), self.pool_size)
        chunks = [missing[index::active_workers] for index in range(active_workers)]
        futures = [
            self.executor.submit(
                self.workers[index].request,
                {**payload, "tags": chunk},
                timeout_seconds=timeout_seconds,
            )
            for index, chunk in enumerate(chunks)
        ]
        combined: list[dict[str, Any]] = []
        for future in futures:
            result = future.result()
            if isinstance(result, dict) and result.get("sidecar_error"):
                raise RuntimeError(str(result["sidecar_error"]))
            if not isinstance(result, list):
                raise RuntimeError("Aspen Process Data returned an unexpected response.")
            combined.extend(item for item in result if isinstance(item, dict))
        if ttl_seconds > 0:
            received_by_id = {str(item.get("id") or ""): item for item in combined}
            with self.cache_lock:
                stored_at = time.monotonic()
                for tag in missing:
                    tag_id = str(tag.get("id") or "")
                    item = received_by_id.get(tag_id)
                    if item is None or str(item.get("error") or "").strip():
                        continue
                    key = self._cache_key(payload, tag)
                    self.cache[key] = (stored_at, item)
                    self.cache.move_to_end(key)
                self._evict_cache(stored_at)
        combined.extend(cached_by_id.values())
        order = {str(item.get("id") or ""): index for index, item in enumerate(tags)}
        combined.sort(key=lambda item: order.get(str(item.get("id") or ""), len(order)))
        return combined

    @staticmethod
    def _cache_key(payload: dict[str, Any], tag: dict[str, Any]) -> tuple[Any, ...]:
        return (
            str(tag.get("id") or ""),
            str(payload.get("start") or ""),
            str(payload.get("end") or ""),
            int(payload.get("windowMinutes") or 0),
            int(payload.get("sampleSeconds") or 0),
            bool(payload.get("includeSeries")),
            bool(payload.get("latestOnly")),
            int(payload.get("maxSeriesRowsPerTag") or 0),
            int(payload.get("maxTransitionRowsPerTag") or 0),
        )

    def _evict_cache(self, now: float) -> None:
        # Entries only need to bridge normal drag/map-switch interactions. Keep
        # the cache deliberately small because a 30-day minute series is large.
        stale_before = now - 120
        stale_keys = [key for key, (stored_at, _item) in self.cache.items() if stored_at < stale_before]
        for key in stale_keys:
            self.cache.pop(key, None)
        while len(self.cache) > 32:
            self.cache.popitem(last=False)

    def snapshot(self) -> dict[str, Any]:
        return {"active": True, "poolSize": self.pool_size, "metrics": self.metrics.snapshot()}

    def shutdown(self) -> None:
        with self.cache_lock:
            self.cache.clear()
        for worker in self.workers:
            worker.stop()
        self.executor.shutdown(wait=False, cancel_futures=True)


_LOCK = threading.Lock()
_SIDECAR: ProcessDataSidecar | None = None
_SIGNATURE: str | None = None
_WARMING = False
_WARMED_SERVERS: frozenset[str] = frozenset()
_WARM_COMPLETE = threading.Event()
_WARM_COMPLETE.set()


def process_data_request(*, powershell: Path, pool_size: int, payload: dict[str, Any], timeout_seconds: int) -> Any:
    global _WARMED_SERVERS
    try:
        return _process_data_sidecar(powershell, pool_size).request(
            payload,
            timeout_seconds=timeout_seconds,
        )
    except Exception:
        # A failed worker may be restarted by the next request. Ensure the next
        # status check also reconnects it instead of trusting stale warm state.
        with _LOCK:
            _WARMED_SERVERS = frozenset()
        raise


def warm_process_data_sidecar(
    *,
    powershell: Path,
    pool_size: int,
    servers: list[str],
    timeout_seconds: int,
    wait: bool = False,
) -> bool:
    global _WARMING, _WARMED_SERVERS
    requested_servers = frozenset(
        str(server).strip().casefold()
        for server in servers
        if str(server).strip()
    )
    if not requested_servers:
        return True
    with _LOCK:
        if requested_servers.issubset(_WARMED_SERVERS):
            return True
        start_warmup = not _WARMING
        if start_warmup:
            _WARMING = True
            _WARM_COMPLETE.clear()

    def warm() -> None:
        global _WARMING, _WARMED_SERVERS
        try:
            _process_data_sidecar(powershell, pool_size).request(
                {"warm": True, "servers": list(servers)},
                timeout_seconds=timeout_seconds,
            )
        except Exception:  # noqa: BLE001 - the first real request retains the ODBC fallback
            pass
        else:
            with _LOCK:
                _WARMED_SERVERS = _WARMED_SERVERS | requested_servers
        finally:
            with _LOCK:
                _WARMING = False
            _WARM_COMPLETE.set()

    if start_warmup:
        threading.Thread(
            target=warm,
            name="lenz-process-data-warmup",
            daemon=True,
        ).start()
    if wait:
        completed = _WARM_COMPLETE.wait(timeout=max(1, timeout_seconds) + 1)
        with _LOCK:
            return completed and requested_servers.issubset(_WARMED_SERVERS)
    return False


def process_data_metrics() -> dict[str, Any]:
    with _LOCK:
        snapshot = (
            _SIDECAR.snapshot()
            if _SIDECAR is not None
            else {"active": False, "metrics": {}}
        )
        return {
            **snapshot,
            "warming": _WARMING,
            "warmedServers": sorted(_WARMED_SERVERS),
        }


def shutdown_process_data_sidecar() -> None:
    global _SIDECAR, _SIGNATURE, _WARMING, _WARMED_SERVERS
    with _LOCK:
        sidecar = _SIDECAR
        _SIDECAR = None
        _SIGNATURE = None
        _WARMING = False
        _WARMED_SERVERS = frozenset()
        _WARM_COMPLETE.set()
    if sidecar is not None:
        sidecar.shutdown()


def _process_data_sidecar(powershell: Path, pool_size: int) -> ProcessDataSidecar:
    global _SIDECAR, _SIGNATURE, _WARMED_SERVERS
    bounded_pool_size = max(1, min(4, int(pool_size or 1)))
    signature = f"{powershell.resolve()}|{bounded_pool_size}"
    previous: ProcessDataSidecar | None = None
    with _LOCK:
        if _SIDECAR is None or _SIGNATURE != signature:
            previous = _SIDECAR
            _SIDECAR = ProcessDataSidecar(powershell=powershell, pool_size=bounded_pool_size)
            _SIGNATURE = signature
            _WARMED_SERVERS = frozenset()
        sidecar = _SIDECAR
    if previous is not None:
        previous.shutdown()
    return sidecar


atexit.register(shutdown_process_data_sidecar)
