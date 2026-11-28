from __future__ import annotations

import json
import hashlib
import math
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .runtime_settings import (
    runtime_setting_bool,
    runtime_setting_int,
    runtime_setting_value,
)
from .tag_identity import TagIdentity, make_tag_key, parse_tag_key


DEFAULT_POWERSHELL32 = r"C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe"
DEFAULT_POLL_SECONDS = 10
MIN_POLL_SECONDS = 10
MIN_SAMPLE_SECONDS = 10
DEFAULT_WINDOW_MINUTES = 120
MIN_MAX_WINDOW_MINUTES = 43200
DEFAULT_MAX_WINDOW_MINUTES = MIN_MAX_WINDOW_MINUTES
DEFAULT_MAX_TAGS = 100
DEFAULT_TIMEOUT_SECONDS = 120
# A 30-day request at one-minute detail is 43,201 inclusive points. Keep that
# resolution in the historian boundary; display decimation happens later and
# must not silently change what was read from IP.21.
MAX_LIVE_SERIES_ROWS_PER_TAG = 43201
MAX_LIVE_RAW_ROWS_PER_TAG = 300000
SOURCE = "live-ip21-odbc"
IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
STANDARD_LIMITATIONS = [
    "Aspen IP.21 polling is read-only and bounded.",
    "Aspen IP.21 receives signals every 10 seconds; LENZ will not request a faster live sample interval.",
]
ODBC_DRIVER_UNAVAILABLE_REASON = (
    "Aspen IP.21 polling unavailable: the AspenTech/IP.21 ODBC driver could not be loaded by this API runtime. "
    "Verify the 32-bit driver install and connection string on the API host."
)


@dataclass(frozen=True)
class LiveHistorianConfig:
    enabled: bool
    powershell32: Path
    connection_string: str
    poll_seconds: int
    window_minutes: int
    max_window_minutes: int
    max_tags: int
    timeout_seconds: int
    transport: str
    sidecar_pool_size: int


def live_historian_status(*, mapping_count: int | None = None) -> dict[str, Any]:
    config = live_historian_config()
    base = _base_payload(config)
    if not config.enabled:
        return {
            **base,
            "available": False,
            "reason": "Aspen IP.21 historian polling is disabled by LENZ_IP21_ENABLED=false.",
        }
    if not config.connection_string:
        return {
            **base,
            "available": False,
            "reason": "Live historian is enabled but LENZ_IP21_CONNECTION_STRING is not configured.",
        }
    if not config.powershell32.exists():
        return {
            **base,
            "available": False,
            "reason": f"Configured 32-bit PowerShell path does not exist: {config.powershell32}",
        }
    if config.transport == "process-data":
        from .process_data_sidecar import warm_process_data_sidecar

        # Connecting Aspen Process Data is expensive, but subsequent batched
        # reads are fast. Start it as soon as the UI checks historian status so
        # the first trend request normally finds an already-warm client. Warm
        # only the configured working sources; eagerly connecting unrelated
        # sources doubles cold-start time on this Aspen client.
        warm_servers = [
            value.strip()
            for value in os.environ.get(
                "LENZ_IP21_WARM_SERVERS",
                "",
            ).split(",")
            if value.strip()
        ]
        warm_process_data_sidecar(
            powershell=config.powershell32,
            pool_size=config.sidecar_pool_size,
            servers=warm_servers,
            timeout_seconds=config.timeout_seconds,
        )
    return {
        **base,
        "available": True,
        "reason": "Ready.",
        "coverage": {"mappingCount": int(mapping_count or 0)} if mapping_count is not None else {},
    }


def live_historian_latest(tags: list[str], *, mappings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return _read_live_historian(tags, mappings=mappings, include_series=False)


def live_historian_history(
    tags: list[str],
    *,
    mappings: list[dict[str, Any]] | None = None,
    window_minutes: int | None = None,
    sample_seconds: int | None = None,
    start: str | None = None,
    end: str | None = None,
) -> dict[str, Any]:
    return _read_live_historian(
        tags,
        mappings=mappings,
        include_series=True,
        window_minutes=window_minutes,
        sample_seconds=sample_seconds,
        start=start,
        end=end,
    )


def _read_live_historian(
    tags: list[str],
    *,
    mappings: list[dict[str, Any]] | None,
    include_series: bool,
    window_minutes: int | None = None,
    sample_seconds: int | None = None,
    start: str | None = None,
    end: str | None = None,
) -> dict[str, Any]:
    config = live_historian_config()
    status = live_historian_status()
    if not status.get("available"):
        return {**status, "tags": []}

    resolved = resolve_live_tag_identities(tags, config=config, mappings=mappings)
    selected_window_minutes = min(
        config.max_window_minutes,
        max(1, int(window_minutes if window_minutes is not None else config.window_minutes)),
    )
    selected_sample_seconds = _selected_sample_seconds(
        selected_window_minutes,
        int(sample_seconds if sample_seconds is not None else config.poll_seconds),
    )
    payload = {
        "connectionString": config.connection_string,
        "windowMinutes": selected_window_minutes,
        "sampleSeconds": selected_sample_seconds,
        "maxRowsPerTag": _raw_rows_per_tag(selected_window_minutes, selected_sample_seconds),
        "maxSeriesRowsPerTag": _series_rows_per_tag(selected_window_minutes, selected_sample_seconds),
        "maxTransitionRowsPerTag": _series_rows_per_tag(selected_window_minutes, MIN_SAMPLE_SECONDS),
        "includeSeries": include_series,
        "latestOnly": not include_series,
        "start": _process_data_query_timestamp(start) if config.transport == "process-data" else _historian_query_timestamp(start),
        "end": _process_data_query_timestamp(end) if config.transport == "process-data" else _historian_query_timestamp(end),
        "tags": [
            {
                "id": item["id"],
                "server": item["server"],
                "map": item["map"],
                "tag": item["tag"],
            }
            for item in resolved
        ],
    }
    from .historian_gateway import (
        HistorianCircuitOpen,
        HistorianQueueFull,
        historian_request_key,
        live_historian_coordinator,
    )

    ttl_setting = "LENZ_IP21_HISTORY_CACHE_TTL_SECONDS" if include_series else "LENZ_IP21_LATEST_CACHE_TTL_SECONDS"
    ttl_default = (
        _env_int("LENZ_IP21_CACHE_TTL_SECONDS", 30)
        if include_series
        else config.poll_seconds
    )
    success_ttl_seconds = max(0, _env_int(ttl_setting, ttl_default))
    payload["cacheTtlSeconds"] = success_ttl_seconds
    coordinator = live_historian_coordinator()
    connection_hash = hashlib.sha256(config.connection_string.encode("utf-8")).hexdigest()

    def execute(request_payload: dict[str, Any], request_resolved: list[dict[str, Any]]) -> dict[str, Any]:
        cache_key = historian_request_key({
            "connectionHash": connection_hash,
            "transport": config.transport,
            "windowMinutes": selected_window_minutes,
            "sampleSeconds": selected_sample_seconds,
            "includeSeries": include_series,
            "start": request_payload["start"],
            "end": request_payload["end"],
            "tags": request_payload["tags"],
        })

        def load() -> dict[str, Any]:
            raw, bridge_error = _invoke_live_historian_bridge(config, request_payload)
            if bridge_error:
                return _unavailable_payload(config, bridge_error)
            try:
                live_tags = _normalize_power_shell_rows(raw, request_resolved, include_series=include_series)
            except ValueError as exc:
                return _unavailable_payload(config, str(exc))
            if not _normalized_live_tags_have_data(live_tags, include_series=include_series):
                errors = [str(item.get("error") or "").strip() for item in live_tags if str(item.get("error") or "").strip()]
                if errors:
                    return _unavailable_payload(config, errors[0])
            return {
                **_base_payload(config),
                "available": True,
                "reason": "Ready.",
                "windowMinutes": selected_window_minutes,
                "sampleSeconds": selected_sample_seconds,
                "tags": live_tags,
            }

        return coordinator.execute(
            cache_key,
            load,
            success_ttl_seconds=success_ttl_seconds,
            wait_timeout_seconds=config.timeout_seconds,
        )

    try:
        if config.transport != "sidecar" or len(resolved) <= 1:
            return execute(payload, resolved)

        requests = [
            ({**payload, "tags": [payload["tags"][index]]}, [item])
            for index, item in enumerate(resolved)
        ]
        with ThreadPoolExecutor(max_workers=min(len(requests), config.sidecar_pool_size)) as executor:
            partials = list(executor.map(lambda request: execute(*request), requests))

        live_tags: list[dict[str, Any]] = []
        failure_reasons: list[str] = []
        for partial in partials:
            live_tags.extend(item for item in partial.get("tags") or [] if isinstance(item, dict))
            if not partial.get("available"):
                reason = str(partial.get("reason") or "").strip()
                if reason:
                    failure_reasons.append(reason)
        if not _normalized_live_tags_have_data(live_tags, include_series=include_series) and failure_reasons:
            return _unavailable_payload(config, failure_reasons[0])
        return {
            **_base_payload(config),
            "available": True,
            "reason": "Ready." if not failure_reasons else f"Partial Aspen response: {failure_reasons[0]}",
            "windowMinutes": selected_window_minutes,
            "sampleSeconds": selected_sample_seconds,
            "tags": live_tags,
        }
    except (HistorianQueueFull, HistorianCircuitOpen) as exc:
        return _unavailable_payload(config, str(exc))


def _invoke_live_historian_bridge(config: LiveHistorianConfig, payload: dict[str, Any]) -> tuple[Any, str | None]:
    if config.transport == "process-data":
        from .historian_sidecar import sidecar_request
        from .process_data_sidecar import process_data_request

        try:
            raw = process_data_request(
                powershell=config.powershell32,
                pool_size=config.sidecar_pool_size,
                payload=payload,
                timeout_seconds=config.timeout_seconds,
            )
            if isinstance(raw, dict) and raw.get("sidecar_error"):
                raise RuntimeError(str(raw["sidecar_error"]))
            if not isinstance(raw, list):
                raise RuntimeError("Aspen Process Data returned an unexpected response.")

            failures = {
                str(item.get("id") or "")
                for item in raw
                if isinstance(item, dict) and str(item.get("error") or "").strip()
            }
            if not failures:
                return raw, None

            # A single unsupported map must not blank otherwise healthy tags.
            # Retry only failed identities through the persistent ODBC workers.
            retry_payload = {
                **payload,
                "tags": [item for item in payload.get("tags") or [] if str(item.get("id") or "") in failures],
            }
            retried = sidecar_request(
                powershell=config.powershell32,
                pool_size=config.sidecar_pool_size,
                payload=retry_payload,
                timeout_seconds=config.timeout_seconds,
            )
            succeeded = [
                item
                for item in raw
                if not (isinstance(item, dict) and str(item.get("id") or "") in failures)
            ]
            return succeeded + (retried if isinstance(retried, list) else []), None
        except TimeoutError:
            return None, f"Aspen IP.21 polling timed out after {config.timeout_seconds} seconds."
        except (OSError, RuntimeError, json.JSONDecodeError):
            # Process Data is the fast path; the established ODBC sidecar is a
            # correctness fallback for hosts or maps that cannot use it.
            try:
                return sidecar_request(
                    powershell=config.powershell32,
                    pool_size=config.sidecar_pool_size,
                    payload=payload,
                    timeout_seconds=config.timeout_seconds,
                ), None
            except TimeoutError:
                return None, f"Aspen IP.21 polling timed out after {config.timeout_seconds} seconds."
            except (OSError, RuntimeError, json.JSONDecodeError) as exc:
                return None, f"Aspen IP.21 polling fallback failed: {_safe_error_text(str(exc))}"

    if config.transport == "sidecar":
        from .historian_sidecar import sidecar_request

        try:
            return sidecar_request(
                powershell=config.powershell32,
                pool_size=config.sidecar_pool_size,
                payload=payload,
                timeout_seconds=config.timeout_seconds,
            ), None
        except TimeoutError:
            return None, f"Aspen IP.21 polling timed out after {config.timeout_seconds} seconds."
        except (OSError, RuntimeError, json.JSONDecodeError) as exc:
            return None, f"Aspen IP.21 polling sidecar failed: {_safe_error_text(str(exc))}"

    command = [
        str(config.powershell32),
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        build_live_historian_script(),
    ]
    try:
        completed = subprocess.run(
            command,
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            timeout=config.timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return None, f"Aspen IP.21 polling timed out after {config.timeout_seconds} seconds."
    except OSError as exc:
        return None, f"Aspen IP.21 polling could not start: {_safe_error_text(str(exc))}"
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "unknown polling error").strip()
        return None, _safe_error_text(detail)
    try:
        return json.loads(completed.stdout or "[]"), None
    except json.JSONDecodeError as exc:
        return None, f"Aspen IP.21 polling returned an unreadable response from the bridge: {exc}"


def live_historian_diagnostics() -> dict[str, Any]:
    from .historian_gateway import live_historian_metrics
    from .historian_sidecar import sidecar_metrics
    from .process_data_sidecar import process_data_metrics

    return {
        "coordinator": live_historian_metrics(),
        "processData": process_data_metrics(),
        "sidecar": sidecar_metrics(),
    }


def clear_live_historian_runtime() -> None:
    from .historian_gateway import clear_live_historian_coordinator
    from .historian_sidecar import shutdown_sidecar_pool
    from .process_data_sidecar import shutdown_process_data_sidecar

    clear_live_historian_coordinator()
    shutdown_process_data_sidecar()
    shutdown_sidecar_pool()


def resolve_live_tag_identities(
    tags: list[str],
    *,
    config: LiveHistorianConfig | None = None,
    mappings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    config = config or live_historian_config()
    requested = _clean_tags(tags)
    if not requested:
        raise ValueError("At least one exact live historian tag identity is required.")
    if len(requested) > config.max_tags:
        raise ValueError(f"Live historian requests are limited to {config.max_tags} tags; received {len(requested)}.")

    requested_identities: list[tuple[str, TagIdentity, str]] = []
    for value in requested:
        identity = _parse_exact_live_identity(value)
        if identity is None:
            raise ValueError(
                "Live historian requests require exact tag identity `server|map|tag`; "
                f"bare tag `{value}` is not accepted."
            )
        requested_identities.append((value, identity, _live_identity_lookup_key(identity.server, identity.map, identity.tag)))

    resolved_by_key = _live_mapping_index(mappings or []) if mappings is not None else {}
    missing_values = [value for value, _identity, key in requested_identities if key not in resolved_by_key]
    if missing_values:
        for item in _resolve_live_tag_identities_from_catalog(missing_values):
            resolved_by_key.setdefault(_live_identity_lookup_key(item.get("server"), item.get("map"), item.get("tag")), item)

    missing = [value for value, _identity, key in requested_identities if key not in resolved_by_key]
    if missing:
        raise ValueError(f"Live historian tag is not available in LENZ: {', '.join(missing)}.")

    resolved: list[dict[str, Any]] = []
    seen: set[str] = set()
    for value, _identity, key in requested_identities:
        if key in seen:
            continue
        seen.add(key)
        resolved.append({**resolved_by_key[key], "id": value})
    return resolved


def _resolve_live_tag_identities_from_mappings(requested: list[str], mappings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = _live_mapping_index(mappings)
    resolved: list[dict[str, Any]] = []
    seen: set[str] = set()
    missing: list[str] = []
    for value in requested:
        identity = _parse_exact_live_identity(value)
        if identity is None:
            raise ValueError(
                "Live historian requests require exact tag identity `server|map|tag`; "
                f"bare tag `{value}` is not accepted."
            )
        key = _live_identity_lookup_key(identity.server, identity.map, identity.tag)
        item = by_id.get(key)
        if item is None:
            missing.append(value)
            continue
        if key in seen:
            continue
        seen.add(key)
        resolved.append({**item, "id": value})
    if missing:
        raise ValueError(f"Live historian tag is not available in LENZ: {', '.join(missing)}.")
    return resolved


def _live_mapping_index(mappings: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for mapping in mappings or []:
        server = str(mapping.get("server") or "").strip()
        map_name = str(mapping.get("map") or mapping.get("mapName") or "").strip()
        tag = str(mapping.get("tag") or mapping.get("tagName") or mapping.get("name") or "").strip()
        key = _live_identity_lookup_key(server, map_name, tag)
        if not server or not map_name or not tag or not key:
            continue
        by_id[key] = {
            "id": key,
            "area": str(mapping.get("area") or ""),
            "server": server,
            "map": map_name,
            "tag": tag,
            "description": str(mapping.get("description") or mapping.get("desc") or tag),
            "units": str(mapping.get("units") or mapping.get("unit") or ""),
        }
    return by_id


def _live_identity_lookup_key(server: Any, map_name: Any, tag: Any) -> str:
    return make_tag_key(server, map_name, tag).casefold()


def _resolve_live_tag_identities_from_catalog(requested: list[str]) -> list[dict[str, Any]]:
    # LENZ always supplies the exact selected identities as mappings.
    # It owns its tag catalog and does not depend on another project's catalog.
    return []


def live_historian_config() -> LiveHistorianConfig:
    poll_seconds = max(MIN_POLL_SECONDS, _env_int("LENZ_IP21_POLL_SECONDS", DEFAULT_POLL_SECONDS))
    max_window_minutes = max(
        MIN_MAX_WINDOW_MINUTES,
        _env_int("LENZ_IP21_MAX_WINDOW_MINUTES", DEFAULT_MAX_WINDOW_MINUTES),
    )
    window_minutes = min(max_window_minutes, max(1, _env_int("LENZ_IP21_WINDOW_MINUTES", DEFAULT_WINDOW_MINUTES)))
    max_tags = max(1, _env_int("LENZ_IP21_MAX_TAGS", DEFAULT_MAX_TAGS))
    timeout_seconds = max(
        20,
        poll_seconds + 15,
        _env_int("LENZ_IP21_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS),
    )
    transport = runtime_setting_value("LENZ_IP21_TRANSPORT", "process-data").strip().casefold()
    if transport not in {"process-data", "process", "sidecar"}:
        transport = "process-data"
    sidecar_pool_size = max(1, min(8, _env_int("LENZ_IP21_SIDECAR_POOL_SIZE", 2)))
    return LiveHistorianConfig(
        enabled=_env_bool("LENZ_IP21_ENABLED", default=False),
        powershell32=Path(runtime_setting_value("LENZ_IP21_POWERSHELL32", DEFAULT_POWERSHELL32)).expanduser(),
        connection_string=os.getenv("LENZ_IP21_CONNECTION_STRING", "").strip(),
        poll_seconds=poll_seconds,
        window_minutes=window_minutes,
        max_window_minutes=max_window_minutes,
        max_tags=max_tags,
        timeout_seconds=timeout_seconds,
        transport=transport,
        sidecar_pool_size=sidecar_pool_size,
    )


def _selected_sample_seconds(window_minutes: int, requested_sample_seconds: int) -> int:
    requested = max(MIN_SAMPLE_SECONDS, int(requested_sample_seconds or MIN_SAMPLE_SECONDS))
    if window_minutes > 1440:
        return max(60, requested)
    return requested


def _series_rows_per_tag(window_minutes: int, sample_seconds: int) -> int:
    seconds = max(MIN_SAMPLE_SECONDS, int(sample_seconds or MIN_SAMPLE_SECONDS))
    expected = int(math.ceil(max(1, window_minutes) * 60 / seconds)) + 1
    return max(1, min(MAX_LIVE_SERIES_ROWS_PER_TAG, expected))


def _raw_rows_per_tag(window_minutes: int, sample_seconds: int) -> int:
    series_rows = _series_rows_per_tag(window_minutes, sample_seconds)
    raw_multiplier = max(1, int(math.ceil(max(MIN_SAMPLE_SECONDS, sample_seconds) / MIN_SAMPLE_SECONDS)))
    return max(series_rows, min(MAX_LIVE_RAW_ROWS_PER_TAG, (series_rows * raw_multiplier) + raw_multiplier))


def build_live_historian_script() -> str:
    return r"""
$ErrorActionPreference = "Stop"
$script:MapDefinitionCache = @{}
$script:ColumnNameCache = @{}

function Assert-SafeIdentifier {
  param([string]$Name, [string]$Label)
  if ([string]::IsNullOrWhiteSpace($Name) -or $Name -notmatch '^[A-Za-z_][A-Za-z0-9_]*$') {
    throw "Unsafe $Label identifier returned by IP.21 metadata: $Name"
  }
  return $Name
}

function Invoke-OdbcRows {
  param(
    [System.Data.Odbc.OdbcConnection]$Connection,
    [string]$Sql,
    [object[]]$Parameters = @()
  )
  $cmd = $Connection.CreateCommand()
  $cmd.CommandText = $Sql
  $cmd.CommandTimeout = 20
  for ($i = 0; $i -lt $Parameters.Count; $i++) {
    $param = $cmd.Parameters.Add("@p$i", [System.Data.Odbc.OdbcType]::VarChar)
    $param.Value = [string]$Parameters[$i]
  }
  $reader = $cmd.ExecuteReader()
  try {
    $rows = New-Object System.Collections.Generic.List[object]
    while ($reader.Read()) {
      $item = [ordered]@{}
      for ($i = 0; $i -lt $reader.FieldCount; $i++) {
        $value = $null
        if (-not $reader.IsDBNull($i)) { $value = $reader.GetValue($i) }
        $item[$reader.GetName($i)] = $value
      }
      $rows.Add([pscustomobject]$item)
    }
    return $rows
  } finally {
    $reader.Close()
    $cmd.Dispose()
  }
}

function Invoke-OdbcFirstRow {
  param(
    [System.Data.Odbc.OdbcConnection]$Connection,
    [string]$Sql,
    [object[]]$Parameters = @()
  )
  $cmd = $Connection.CreateCommand()
  $cmd.CommandText = $Sql
  $cmd.CommandTimeout = 20
  for ($i = 0; $i -lt $Parameters.Count; $i++) {
    $param = $cmd.Parameters.Add("@p$i", [System.Data.Odbc.OdbcType]::VarChar)
    $param.Value = [string]$Parameters[$i]
  }
  $reader = $cmd.ExecuteReader([System.Data.CommandBehavior]::SingleRow)
  try {
    if (-not $reader.Read()) { return $null }
    $item = [ordered]@{}
    for ($i = 0; $i -lt $reader.FieldCount; $i++) {
      $value = $null
      if (-not $reader.IsDBNull($i)) { $value = $reader.GetValue($i) }
      $item[$reader.GetName($i)] = $value
    }
    return [pscustomobject]$item
  } finally {
    $reader.Close()
    $cmd.Dispose()
  }
}

function Select-SafeIdentifierCandidates {
  param([object[]]$Candidates, [string]$Label)
  $out = New-Object System.Collections.Generic.List[string]
  foreach ($candidate in @($Candidates)) {
    $clean = [string]$candidate
    if ([string]::IsNullOrWhiteSpace($clean)) { continue }
    $safe = Assert-SafeIdentifier -Name $clean.Trim() -Label $Label
    if (-not $out.Contains($safe)) { $out.Add($safe) }
  }
  if ($out.Count -eq 0) { throw "No safe $Label candidates were available." }
  return @($out)
}

function Get-OdbcColumnNames {
  param([System.Data.Odbc.OdbcConnection]$Connection, [string]$Table)
  $cacheKey = $Table.Trim().ToUpperInvariant()
  if ($script:ColumnNameCache.ContainsKey($cacheKey)) {
    return @($script:ColumnNameCache[$cacheKey])
  }
  $cmd = $Connection.CreateCommand()
  $cmd.CommandText = "SELECT * FROM $Table WHERE 1 = 0"
  $cmd.CommandTimeout = 20
  $reader = $cmd.ExecuteReader()
  try {
    $schema = $reader.GetSchemaTable()
    $columns = New-Object System.Collections.Generic.List[string]
    foreach ($row in $schema.Rows) {
      $name = [string]$row["ColumnName"]
      if (-not [string]::IsNullOrWhiteSpace($name)) { $columns.Add($name) }
    }
    $resolved = @($columns)
    $script:ColumnNameCache[$cacheKey] = $resolved
    return $resolved
  } finally {
    $reader.Close()
    $cmd.Dispose()
  }
}

function Select-ExistingColumnCandidates {
  param([object[]]$Candidates, [object[]]$Columns)
  $safeCandidates = Select-SafeIdentifierCandidates -Candidates $Candidates -Label "column"
  $available = @($Columns)
  if ($available.Count -eq 0) { return $safeCandidates }
  $byUpper = @{}
  foreach ($column in $available) {
    $text = [string]$column
    if ([string]::IsNullOrWhiteSpace($text)) { continue }
    $byUpper[$text.ToUpperInvariant()] = $text
  }
  $out = New-Object System.Collections.Generic.List[string]
  foreach ($candidate in $safeCandidates) {
    $match = $byUpper[$candidate.ToUpperInvariant()]
    if ($match -and -not $out.Contains($match)) { $out.Add($match) }
  }
  if ($out.Count -gt 0) { return @($out) }
  return $safeCandidates
}

function Test-RecoverableColumnError {
  param([string]$Message)
  return [string]$Message -match 'Column or Variable\s+"?[A-Za-z_][A-Za-z0-9_]*"?\s+not found|invalid column|unknown column|different repeat area'
}

function Select-EvenlySpacedRows {
  param([object[]]$Rows, [int]$MaxRows)
  $array = @($Rows)
  if ($MaxRows -le 0 -or $array.Count -le $MaxRows) { return $array }
  if ($MaxRows -eq 1) { return @($array[$array.Count - 1]) }
  $out = New-Object System.Collections.Generic.List[object]
  $span = [double]($array.Count - 1)
  for ($i = 0; $i -lt $MaxRows; $i++) {
    $index = [int][Math]::Round(($i * $span) / [double]($MaxRows - 1))
    $out.Add($array[$index])
  }
  return $out.ToArray()
}

function New-FailedTagResult {
  param([object]$Tag, [string]$Table, [string]$MapSource, [string]$Message, [int]$WindowMinutes, [int]$SampleSeconds)
  return [pscustomobject]@{
    id = [string]$Tag.id
    server = [string]$Tag.server
    map = [string]$Tag.map
    tag = [string]$Tag.tag
    table = [string]$Table
    map_source = [string]$MapSource
    value_column = $null
    time_column = $null
    latest_ts = $null
    latest_value = $null
    window_minutes = $WindowMinutes
    sample_seconds = [Math]::Max(10, $SampleSeconds)
    window_rows = 0
    lag_minutes = $null
    error = [string]$Message
    series = @()
  }
}

function Get-FallbackMapDefinition {
  param([string]$Map)
  $normalized = ($Map -replace '[^A-Za-z0-9]', '').ToUpperInvariant()
  switch ($normalized) {
    "UNIQANALOGPVMAP" { return @{ table = "UNIQ_AnalogDef"; time = "PV_TREND_TIME"; value = "PV_TREND_VALUE"; time_candidates = @("PV_TREND_TIME", "IP_TREND_TIME", "TREND_TIME", "TS"); value_candidates = @("PV_TREND_VALUE", "IP_VALUE", "VALUE", "PV", "VALUE_NUM"); source = "fallback" } }
    "UNIQANAIVPMAP" { return @{ table = "UNIQ_AnalogDef"; time = "IVP_TREND_TIME"; value = "IVP_TREND_VALUE"; time_candidates = @("IVP_TREND_TIME", "PV_TREND_TIME", "IP_TREND_TIME", "TREND_TIME", "TS"); value_candidates = @("IVP_TREND_VALUE", "PV_TREND_VALUE", "IP_VALUE", "VALUE", "VALUE_NUM"); source = "fallback" } }
    "UNIQANALOGSPMAP" { return @{ table = "UNIQ_AnalogDef"; time = "SP_TREND_TIME"; value = "SP_TREND_VALUE"; time_candidates = @("SP_TREND_TIME", "PV_TREND_TIME", "IP_TREND_TIME", "TREND_TIME", "TS"); value_candidates = @("SP_TREND_VALUE", "SP_VALUE", "PV_TREND_VALUE", "IP_VALUE", "VALUE", "VALUE_NUM"); source = "fallback" } }
    "UNIQDISCPVMAP" { return @{ table = "UNIQ_DiscreteDef"; time = "PV_TREND_TIME"; value = "PV_TREND_VALUE"; time_candidates = @("PV_TREND_TIME", "IP_TREND_TIME", "TREND_TIME", "TS"); value_candidates = @("PV_TREND_VALUE", "IP_VALUE", "VALUE", "PV", "VALUE_NUM"); source = "fallback" } }
    "UNIQDISCSPMAP" { return @{ table = "UNIQ_DiscreteDef"; time = "SP_TREND_TIME"; value = "SP_TREND_VALUE"; time_candidates = @("SP_TREND_TIME", "PV_TREND_TIME", "IP_TREND_TIME", "TREND_TIME", "TS"); value_candidates = @("SP_TREND_VALUE", "SP_VALUE", "PV_TREND_VALUE", "IP_VALUE", "VALUE", "VALUE_NUM"); source = "fallback" } }
    default { return $null }
  }
}

function Get-MapDefinition {
  param([System.Data.Odbc.OdbcConnection]$Connection, [string]$Map)
  $cacheKey = $Map.Trim().ToUpperInvariant()
  if ($script:MapDefinitionCache.ContainsKey($cacheKey)) {
    return $script:MapDefinitionCache[$cacheKey]
  }
  $fallback = Get-FallbackMapDefinition -Map $Map
  try {
    $atMapRows = Invoke-OdbcRows -Connection $Connection `
      -Sql "SELECT * FROM AtMapDef WHERE Map = ? OR MapName = ? OR MAP = ? OR MAPNAME = ?" `
      -Parameters @($Map, $Map, $Map, $Map)
    foreach ($row in $atMapRows) {
      $props = @{}
      foreach ($prop in $row.PSObject.Properties) { $props[$prop.Name.ToUpperInvariant()] = [string]$prop.Value }
      $table = $props["TABLE"]
      if (-not $table) { $table = $props["DEF_TABLE"] }
      if (-not $table) { $table = $props["DEFTABLE"] }
      if (-not $table) { $table = $props["TABLE_NAME"] }
      $time = $props["TIME_COLUMN"]
      if (-not $time) { $time = $props["TREND_TIME_COLUMN"] }
      if (-not $time) { $time = $props["PV_TREND_TIME"] }
      $value = $props["VALUE_COLUMN"]
      if (-not $value) { $value = $props["TREND_VALUE_COLUMN"] }
      if (-not $value) { $value = $props["PV_TREND_VALUE"] }
      if ($table -and $time -and $value) {
        $timeCandidates = @($time)
        $valueCandidates = @($value)
        if ($fallback) {
          $timeCandidates += @($fallback.time_candidates)
          $valueCandidates += @($fallback.value_candidates)
        }
        $timeCandidates += @("PV_TREND_TIME", "IP_TREND_TIME", "TREND_TIME", "TS")
        $valueCandidates += @("PV_TREND_VALUE", "IP_VALUE", "VALUE", "VALUE_NUM")
        $resolved = @{ table = $table; time = $time; value = $value; time_candidates = $timeCandidates; value_candidates = $valueCandidates; source = "AtMapDef" }
        $script:MapDefinitionCache[$cacheKey] = $resolved
        return $resolved
      }
    }
  } catch {
    if (-not $fallback) { throw }
  }
  if ($fallback) {
    $script:MapDefinitionCache[$cacheKey] = $fallback
    return $fallback
  }
  throw "No safe AtMapDef mapping was found for $Map"
}

function Get-SampledSeriesRows {
  param(
    [object[]]$Rows,
    [int]$SampleSeconds,
    [int]$MaxSeriesRows,
    [bool]$PreserveChanges,
    [int]$MaxTransitionRows
  )
  $maxRows = [Math]::Max(1, $MaxSeriesRows)
  $sample = [Math]::Max(10, $SampleSeconds)
  if (-not $Rows -or $Rows.Count -eq 0) { return @() }
  $sortedRows = @($Rows | Sort-Object TS)
  if ($PreserveChanges) {
    $changes = New-Object System.Collections.Generic.List[object]
    $previousKey = $null
    foreach ($row in $sortedRows) {
      $valueKey = if ($null -eq $row.VALUE) { "<NULL>" } else { ([string]$row.VALUE).Trim().ToUpperInvariant() }
      if ($changes.Count -eq 0 -or $valueKey -ne $previousKey) {
        $changes.Add($row)
        $previousKey = $valueKey
      }
    }
    if ($changes.Count -gt 0) {
      $lastRow = $sortedRows[$sortedRows.Count - 1]
      $lastChange = $changes[$changes.Count - 1]
      if ([string]$lastChange.TS -ne [string]$lastRow.TS) { $changes.Add($lastRow) }
    }
    return @(Select-EvenlySpacedRows -Rows $changes.ToArray() -MaxRows ([Math]::Max(1, $MaxTransitionRows)))
  }
  if ($sample -le 10) {
    return @($sortedRows | Select-Object -First $maxRows)
  }

  $epoch = [DateTime]::new(1970, 1, 1, 0, 0, 0, [DateTimeKind]::Unspecified)
  $byBucket = @{}
  foreach ($row in $Rows) {
    try {
      $dt = [DateTime]::Parse([string]$row.TS, [System.Globalization.CultureInfo]::InvariantCulture)
    } catch {
      try { $dt = [DateTime]::Parse([string]$row.TS) } catch { continue }
    }
    $bucketSeconds = [Int64]([Math]::Floor((($dt - $epoch).TotalSeconds) / $sample) * $sample)
    if (-not $byBucket.ContainsKey($bucketSeconds)) {
      $bucketTimestamp = $epoch.AddSeconds($bucketSeconds).ToString("dd-MMM-yy HH:mm:ss", [System.Globalization.CultureInfo]::InvariantCulture).ToUpperInvariant()
      $byBucket[$bucketSeconds] = [pscustomobject]@{ TS = $bucketTimestamp; VALUE = $row.VALUE }
    }
  }
  return @($byBucket.GetEnumerator() | Sort-Object { [Int64]$_.Name } | Select-Object -First $maxRows | ForEach-Object { $_.Value })
}

function Format-HistoryTimestampLiteral {
  param([string]$Value)
  try {
    return ([DateTime]::Parse([string]$Value, [System.Globalization.CultureInfo]::InvariantCulture)).ToString("yyyy-MM-dd HH:mm:ss", [System.Globalization.CultureInfo]::InvariantCulture)
  } catch {
    return [string]$Value
  }
}

function Invoke-UniqHistoryRows {
  param(
    [System.Data.Odbc.OdbcConnection]$Connection,
    [string]$Table,
    [string]$TimeColumn,
    [string]$ValueColumn,
    [string]$Tag,
    [string]$Start,
    [string]$End,
    [int]$MaxPages
  )
  $repeatPageRows = 100000
  $out = New-Object System.Collections.Generic.List[object]
  $pageEnd = $End
  $exclusiveEnd = $false
  for ($page = 0; $page -lt [Math]::Max(1, $MaxPages); $page++) {
    $sql = "SELECT $TimeColumn AS TS, $ValueColumn AS VALUE FROM $Table WHERE NAME = ? AND $TimeColumn >= ?"
    $params = @($Tag, $Start)
    if (-not [string]::IsNullOrWhiteSpace($pageEnd)) {
      if ($exclusiveEnd) {
        $sql = "$sql AND $TimeColumn < ?"
      } else {
        $sql = "$sql AND $TimeColumn <= ?"
      }
      $params += $pageEnd
    }
    $sql = "$sql ORDER BY $TimeColumn DESC"
    $pageRows = @(Invoke-OdbcRows -Connection $Connection -Sql $sql -Parameters $params)
    foreach ($row in $pageRows) { $out.Add($row) }
    if ($pageRows.Count -lt $repeatPageRows) { break }
    $oldestTimestamp = [string]$pageRows[$pageRows.Count - 1].TS
    if ([string]::IsNullOrWhiteSpace($oldestTimestamp) -or $oldestTimestamp -eq $pageEnd) { break }
    $pageEnd = $oldestTimestamp
    $exclusiveEnd = $true
  }
  return $out.ToArray()
}

function Read-HistoryForTag {
  param(
    [System.Data.Odbc.OdbcConnection]$Connection,
    [object]$Tag,
    [int]$WindowMinutes,
    [int]$MaxRows,
    [int]$MaxSeriesRows,
    [int]$MaxTransitionRows,
    [int]$SampleSeconds,
    [string]$Start,
    [string]$End,
    [bool]$IncludeSeries,
    [bool]$LatestOnly
  )
  $startText = $Start
  if ([string]::IsNullOrWhiteSpace($startText)) {
    $startText = (Get-Date).AddMinutes(-1 * $WindowMinutes).ToString("dd-MMM-yy HH:mm:ss", [System.Globalization.CultureInfo]::InvariantCulture).ToUpperInvariant()
  }
  $hasEnd = -not [string]::IsNullOrWhiteSpace($End)
  $isUniq = [string]$Tag.map -match '^UNIQ_'
  $isDiscrete = [string]$Tag.map -match 'DISC'
  if ($isUniq) {
    $def = Get-MapDefinition -Connection $Connection -Map ([string]$Tag.map)
    $table = Assert-SafeIdentifier -Name ([string]$def.table) -Label "table"
    $source = $def.source
    $timeCandidates = @($def.time_candidates)
    if ($timeCandidates.Count -eq 0) { $timeCandidates = @($def.time) }
    $valueCandidates = @($def.value_candidates)
    if ($valueCandidates.Count -eq 0) { $valueCandidates = @($def.value) }
  } else {
    $table = "HISTORY"
    $source = "HISTORY"
    $timeCandidates = @("TS", "IP_TREND_TIME", "PV_TREND_TIME", "TREND_TIME")
    $valueCandidates = @("VALUE", "IP_VALUE", "PV_TREND_VALUE", "VALUE_NUM")
  }
  $rows = $null
  $timeColumn = $null
  $valueColumn = $null
  $lastError = $null
  if (-not $isUniq) {
    $historyPeriod = [Math]::Max(10, $SampleSeconds) * 10
    $historyStart = Format-HistoryTimestampLiteral -Value $startText
    $sql = "SELECT TS AS TS, VALUE AS VALUE FROM HISTORY WHERE NAME = ? AND PERIOD = $historyPeriod AND REQUEST = 2 AND TS >= TIMESTAMP'$historyStart'"
    $params = @([string]$Tag.tag)
    if ($hasEnd) {
      $historyEnd = Format-HistoryTimestampLiteral -Value $End
      $sql = "$sql AND TS <= TIMESTAMP'$historyEnd'"
    }
    $sql = "$sql ORDER BY TS DESC"
    try {
      if ($LatestOnly) {
        $firstRow = Invoke-OdbcFirstRow -Connection $Connection -Sql $sql -Parameters $params
        $rows = if ($null -eq $firstRow) { @() } else { @($firstRow) }
      } else {
        $rows = Invoke-OdbcRows -Connection $Connection -Sql $sql -Parameters $params
      }
      $timeColumn = "TS"
      $valueColumn = "VALUE"
    } catch {
      $lastError = $_.Exception.Message
    }
  } else {
    try {
      $columns = Get-OdbcColumnNames -Connection $Connection -Table $table
    } catch {
      $columns = @()
    }
    $timeCandidates = Select-ExistingColumnCandidates -Candidates $timeCandidates -Columns $columns
    $valueCandidates = Select-ExistingColumnCandidates -Candidates $valueCandidates -Columns $columns
    foreach ($candidateTime in $timeCandidates) {
      foreach ($candidateValue in $valueCandidates) {
        $timeCandidate = Assert-SafeIdentifier -Name ([string]$candidateTime) -Label "time column"
        $valueCandidate = Assert-SafeIdentifier -Name ([string]$candidateValue) -Label "value column"
        $sql = "SELECT $timeCandidate AS TS, $valueCandidate AS VALUE FROM $table WHERE NAME = ? AND $timeCandidate >= ?"
        $params = @([string]$Tag.tag, $startText)
        if ($hasEnd) {
          $sql = "$sql AND $timeCandidate <= ?"
          $params += $End
        }
        $sql = "$sql ORDER BY $timeCandidate DESC"
        try {
          if ($LatestOnly) {
            $firstRow = Invoke-OdbcFirstRow -Connection $Connection -Sql $sql -Parameters $params
            $rows = if ($null -eq $firstRow) { @() } else { @($firstRow) }
          } else {
            $maxPages = [int][Math]::Ceiling((([double]$WindowMinutes * 60.0) / 10.0) / 100000.0) + 1
            $rows = @(Invoke-UniqHistoryRows -Connection $Connection -Table $table -TimeColumn $timeCandidate -ValueColumn $valueCandidate -Tag ([string]$Tag.tag) -Start $startText -End $End -MaxPages $maxPages)
          }
          $timeColumn = $timeCandidate
          $valueColumn = $valueCandidate
          break
        } catch {
          $lastError = $_.Exception.Message
          if (-not (Test-RecoverableColumnError -Message $lastError)) {
            break
          }
        }
      }
      if ($rows -ne $null -or ($lastError -and -not (Test-RecoverableColumnError -Message $lastError))) { break }
    }
  }
  if ($rows -eq $null) {
    $message = $lastError
    if ([string]::IsNullOrWhiteSpace($message)) {
      $message = "No usable trend time/value columns were found for map $([string]$Tag.map)."
    }
    return New-FailedTagResult -Tag $Tag -Table $table -MapSource $source -Message $message -WindowMinutes $WindowMinutes -SampleSeconds $SampleSeconds
  }
  if ([string]::IsNullOrWhiteSpace($timeColumn) -or [string]::IsNullOrWhiteSpace($valueColumn)) {
    return New-FailedTagResult -Tag $Tag -Table $table -MapSource $source -Message "No usable trend time/value columns were selected for map $([string]$Tag.map)." -WindowMinutes $WindowMinutes -SampleSeconds $SampleSeconds
  }
  if ($isDiscrete -and $IncludeSeries) {
    try {
      $seedSql = "SELECT $timeColumn AS TS, $valueColumn AS VALUE FROM $table WHERE NAME = ? AND $timeColumn < ? ORDER BY $timeColumn DESC"
      $seedRow = Invoke-OdbcFirstRow -Connection $Connection -Sql $seedSql -Parameters @([string]$Tag.tag, $startText)
      if ($null -ne $seedRow) {
        $rows = @($rows) + @([pscustomobject]@{ TS = $startText; VALUE = $seedRow.VALUE })
      }
    } catch {
      # A seed improves the left edge of a state trace, but a source that cannot
      # provide it should still return every transition inside the requested window.
    }
  }
  $allRows = @($rows)
  $limitedRows = @(Select-EvenlySpacedRows -Rows @($allRows | Sort-Object TS) -MaxRows $MaxRows)
  $latest = $null
  if ($allRows.Count -gt 0) { $latest = @($allRows | Select-Object -First 1)[0] }
  $latestTs = $null
  $latestValue = $null
  $lagMinutes = $null
  if ($latest) {
    $latestTs = [string]$latest.TS
    $latestValue = $latest.VALUE
    try {
      $dt = [DateTime]::Parse($latestTs)
      $lagMinutes = [Math]::Round(((Get-Date) - $dt).TotalMinutes, 3)
    } catch {
      $lagMinutes = $null
    }
  }
  $seriesRows = @()
  if ($IncludeSeries) {
    $samplingRows = $allRows
    $sampledRows = Get-SampledSeriesRows -Rows $samplingRows -SampleSeconds $SampleSeconds -MaxSeriesRows $MaxSeriesRows -PreserveChanges $isDiscrete -MaxTransitionRows $MaxTransitionRows
    $seriesRows = @($sampledRows | ForEach-Object {
      [pscustomobject]@{ ts = [string]$_.TS; value = $_.VALUE }
    })
  }
  $windowRows = if ($IncludeSeries) { $seriesRows.Count } else { $limitedRows.Count }
  return [pscustomobject]@{
    id = [string]$Tag.id
    server = [string]$Tag.server
    map = [string]$Tag.map
    tag = [string]$Tag.tag
    table = $table
    map_source = $source
    value_column = $valueColumn
    time_column = $timeColumn
    latest_ts = $latestTs
    latest_value = $latestValue
    window_minutes = $WindowMinutes
    sample_seconds = [Math]::Max(10, $SampleSeconds)
    series_kind = $(if ($isDiscrete) { "discrete" } else { "analog" })
    window_rows = $windowRows
    lag_minutes = $lagMinutes
    series = $seriesRows
  }
}

$raw = [Console]::In.ReadToEnd()
$payload = $raw | ConvertFrom-Json
Add-Type -AssemblyName System.Data
$connection = New-Object System.Data.Odbc.OdbcConnection($payload.connectionString)
$connection.Open()
try {
  $out = New-Object System.Collections.Generic.List[object]
  foreach ($tag in $payload.tags) {
    try {
      $out.Add((Read-HistoryForTag -Connection $connection -Tag $tag -WindowMinutes ([int]$payload.windowMinutes) -MaxRows ([int]$payload.maxRowsPerTag) -MaxSeriesRows ([int]$payload.maxSeriesRowsPerTag) -MaxTransitionRows ([int]$payload.maxTransitionRowsPerTag) -SampleSeconds ([int]$payload.sampleSeconds) -Start ([string]$payload.start) -End ([string]$payload.end) -IncludeSeries ([bool]$payload.includeSeries) -LatestOnly ([bool]$payload.latestOnly)))
    } catch {
      $out.Add((New-FailedTagResult -Tag $tag -Table "" -MapSource "unavailable" -Message $_.Exception.Message -WindowMinutes ([int]$payload.windowMinutes) -SampleSeconds ([int]$payload.sampleSeconds)))
    }
  }
  $out | ConvertTo-Json -Depth 8
} finally {
  $connection.Close()
  $connection.Dispose()
}
""".strip()


def _normalize_power_shell_rows(raw: Any, requested: list[dict[str, Any]], *, include_series: bool = False) -> list[dict[str, Any]]:
    if isinstance(raw, dict):
        rows = raw.get("tags")
        if rows is None and (raw.get("tag") or raw.get("id")):
            rows = raw
        elif rows is None:
            rows = []
    else:
        rows = raw
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        raise ValueError("Aspen IP.21 polling returned a non-list payload.")
    by_identity: dict[tuple[str, str, str], dict[str, Any]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        for field in ("table", "value_column", "time_column"):
            value = row.get(field)
            if value and not _safe_identifier(str(value)):
                raise ValueError(f"Unsafe AtMapDef identifier returned by live historian: {value}")
        key = tuple(
            str(row.get(field) or "").strip().casefold()
            for field in ("server", "map", "tag")
        )
        by_identity[key] = row
        row_id = str(row.get("id") or "").strip()
        if row_id:
            by_id[row_id.casefold()] = row

    output: list[dict[str, Any]] = []
    for item in requested:
        row = by_id.get(str(item["id"]).casefold()) or by_identity.get(tuple(
            str(item[field]).casefold() for field in ("server", "map", "tag")
        ))
        if row is None:
            row = next(
                (
                    candidate
                    for candidate in rows
                    if isinstance(candidate, dict)
                    and str(candidate.get("map") or "").strip().casefold() == str(item["map"]).casefold()
                    and str(candidate.get("tag") or "").strip().casefold() == str(item["tag"]).casefold()
                ),
                {},
            )
        raw_value = row.get("latest_value", row.get("value")) if isinstance(row, dict) else None
        value = _historian_value_number(raw_value)
        value_text = _value_text(raw_value)
        latest_timestamp = _normalize_timestamp(row.get("latest_ts", row.get("latestTimestamp"))) if isinstance(row, dict) else None
        raw_error = str(row.get("error") or row.get("reason") or "") if isinstance(row, dict) else ""
        error = _safe_error_text(raw_error) if raw_error.strip() else ""
        normalized = {
            "id": item["id"],
            "server": item["server"],
            "map": item["map"],
            "tag": item["tag"],
            "description": item.get("description") or item["tag"],
            "units": item.get("units") or item.get("unit") or "",
            "latestTimestamp": latest_timestamp,
            "value": value,
            "valueText": value_text,
            "quality": _historian_value_quality(raw_value, value),
            "lagMinutes": _numeric_value(row.get("lag_minutes", row.get("lagMinutes"))) if isinstance(row, dict) else None,
            "windowRows": int(row.get("window_rows") or row.get("windowRows") or 0) if isinstance(row, dict) else 0,
            "sampleSeconds": max(MIN_SAMPLE_SECONDS, int(row.get("sample_seconds") or row.get("sampleSeconds") or MIN_SAMPLE_SECONDS)) if isinstance(row, dict) else MIN_SAMPLE_SECONDS,
            "table": str(row.get("table") or "") if isinstance(row, dict) else "",
            "mapSource": str(row.get("map_source") or row.get("mapSource") or "") if isinstance(row, dict) else "",
            "seriesKind": str(row.get("series_kind") or row.get("seriesKind") or ("discrete" if "disc" in str(item["map"]).casefold() else "analog")),
        }
        if error:
            normalized["error"] = error
        if include_series:
            normalized["series"] = _normalize_series_rows(row.get("series") if isinstance(row, dict) else [])
        output.append(normalized)
    return output


def _normalized_live_tags_have_data(tags: list[dict[str, Any]], *, include_series: bool) -> bool:
    for item in tags:
        if include_series and item.get("series"):
            return True
        if not include_series and item.get("value") is not None:
            return True
    return False


def _normalize_series_rows(raw_series: Any) -> list[dict[str, Any]]:
    if isinstance(raw_series, dict):
        raw_series = [raw_series]
    if not isinstance(raw_series, list):
        return []
    points: list[dict[str, Any]] = []
    for item in raw_series:
        if not isinstance(item, dict):
            continue
        raw_value = item.get("value", item.get("v"))
        value = _historian_value_number(raw_value)
        value_text = _value_text(raw_value)
        timestamp = _normalize_timestamp(item.get("ts", item.get("t")))
        if value is None and value_text is None:
            continue
        if not timestamp:
            continue
        quality = _historian_value_quality(raw_value, value)
        point = {"t": timestamp, "value": value}
        if value_text is not None and _numeric_value(raw_value) is None:
            point["valueText"] = value_text
        if quality != "numeric":
            point["quality"] = quality
        points.append(point)
    return points


def _base_payload(config: LiveHistorianConfig) -> dict[str, Any]:
    return {
        "available": False,
        "enabled": config.enabled,
        "source": SOURCE,
        "pollSeconds": config.poll_seconds,
        "windowMinutes": config.window_minutes,
        "maxWindowMinutes": config.max_window_minutes,
        "tagCap": config.max_tags,
        "transport": config.transport,
        "processDataPoolSize": config.sidecar_pool_size if config.transport == "process-data" else 0,
        "sidecarPoolSize": config.sidecar_pool_size if config.transport == "sidecar" else 0,
        "limitations": list(STANDARD_LIMITATIONS),
    }


def _unavailable_payload(config: LiveHistorianConfig, reason: str) -> dict[str, Any]:
    return {
        **_base_payload(config),
        "available": False,
        "reason": reason,
        "tags": [],
    }


def _parse_exact_live_identity(value: str) -> TagIdentity | None:
    identity = parse_tag_key(value)
    if identity is not None:
        return identity
    text = str(value or "").strip()
    if "::" in text and "|" not in text:
        parts = [part.strip() for part in text.split("::")]
        if len(parts) == 3 and all(parts):
            return TagIdentity(server=parts[0], map=parts[1], tag=parts[2])
    return None


def _clean_tags(tags: list[str]) -> list[str]:
    seen: set[str] = set()
    selected: list[str] = []
    for tag in tags:
        clean = str(tag or "").strip()
        normalized = clean.casefold()
        if not clean or normalized in seen:
            continue
        seen.add(normalized)
        selected.append(clean)
    return selected


def _env_bool(name: str, *, default: bool) -> bool:
    return runtime_setting_bool(name, default=default)


def _env_int(name: str, default: int) -> int:
    return runtime_setting_int(name, default)


def _safe_identifier(value: str) -> bool:
    return bool(IDENTIFIER_RE.fullmatch(value))


def _numeric_value(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _historian_value_number(value: Any) -> float | None:
    numeric = _numeric_value(value)
    if numeric is not None:
        return numeric
    text = str(value or "").strip().casefold()
    if not text:
        return None
    normalized = re.sub(r"[^a-z0-9]+", "", text)
    if normalized in {"on", "open", "opened", "running", "run", "started", "start", "true", "yes", "active", "energized"}:
        return 1.0
    if normalized in {"off", "closed", "close", "stopped", "stop", "false", "no", "inactive", "deenergized", "deenergised"}:
        return 0.0
    return None


def _historian_value_quality(raw_value: Any, numeric_value: float | None) -> str:
    if numeric_value is None:
        return "discrete-text" if _value_text(raw_value) is not None else "unavailable"
    if _numeric_value(raw_value) is not None:
        return "numeric"
    return "discrete"


def _value_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:200] if text else None


def _normalize_timestamp(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    normalized = text.replace(" ", "T", 1)
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        parsed = _parse_aspen_timestamp(text)
        if parsed is None:
            return text
    return parsed.isoformat(timespec="milliseconds")


def _historian_query_timestamp(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    normalized = text.replace(" ", "T", 1)
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return text
    return _aspen_timestamp(parsed)


def _process_data_query_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    clean = str(value).strip()
    return clean or None


def _aspen_timestamp(value: datetime) -> str:
    months = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
    return f"{value.day:02d}-{months[value.month - 1]}-{value.year % 100:02d} {value.hour:02d}:{value.minute:02d}:{value.second:02d}"


def _parse_aspen_timestamp(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%d-%b-%y %H:%M:%S.%f", "%d-%b-%y %H:%M:%S", "%d-%b-%Y %H:%M:%S.%f", "%d-%b-%Y %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _safe_error_text(value: str) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    lower = text.casefold()
    if any(
        token in lower
        for token in (
            "specified driver could not be loaded",
            "ip21odbc.dll",
            "aspentech sqlplus",
            "error [im003]",
            "system error 126",
            "data source name not found",
        )
    ):
        return ODBC_DRIVER_UNAVAILABLE_REASON
    column_match = re.search(r'Column or Variable\s+"?([A-Za-z_][A-Za-z0-9_]*)"?\s+not found', text, re.IGNORECASE)
    if column_match:
        column = column_match.group(1)
        return (
            f"Live historian query could not find IP.21 trend column {column}; "
            "LENZ tried safe map column candidates. Review this tag's server/map mapping or AtMapDef definition."
        )
    text = re.sub(r'\s+At line:\d+\s+char:\d+.*$', "", text, flags=re.IGNORECASE)
    text = re.sub(r'Exception calling "(ExecuteReader|Open)" with "\d+" argument\(s\):\s*', "", text)
    text = re.sub(r"(?i)ERROR\s+\[[A-Z0-9]+\]\s*", "", text).strip(' "')
    detail = text[:450].strip()
    return f"Aspen IP.21 polling failed: {detail}" if detail else "Aspen IP.21 polling failed: unknown error"
