from __future__ import annotations

import base64
import json
import math
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterator, Sequence
from zoneinfo import ZoneInfo

from .config import IP21_ENV_PATH, LIVE_SAMPLE_SECONDS
from .ip21_cache import (
    catalog_refresh_in_progress,
    catalog_refresh_lease,
    mark_catalog_validated,
    read_catalog_cache,
    validation_is_fresh,
    write_catalog_cache,
)
from .models import (
    TagIdentity,
    historian_map_is_discrete,
    historian_map_is_numeric,
)


PLANT_TIME_ZONE = ZoneInfo("America/Chicago")
DEFAULT_SERVER = "ExampleHistorian"
DEFAULT_HISTORY_TAG_BATCH_SIZE = 40
DEFAULT_HISTORY_BATCH_VALUES = 50_000
CATALOG_MAP_TABLES = (
    "IP_ANALOGMAP",
    "IP_DISCRETEMAP",
    "IP_TEXTMAP",
    "UNIQ_ANAIVPMAP",
    "UNIQ_ANALOGIMAP",
    "UNIQ_ANALOGMODE",
    "UNIQ_ANALOGPVMAP",
    "UNIQ_ANALOGSPMAP",
    "UNIQ_DISCPVMAP",
    "UNIQ_DISCSPMAP",
    "UNIQ_DISCSTMAP",
    "UNIQ_LCPM6MAP",
    "UNIQ_LCPMOMAP",
)


def _environment_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


_SAFE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class LiveIP21Unavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class LiveIP21WarmResult:
    tags: tuple[TagIdentity, ...]
    catalog_from_cache: bool
    validation_from_cache: bool
    catalog_stale: bool = False
    catalog_refresh_requested: bool = False


_catalog_refresh_guard = threading.Lock()
_catalog_refresh_thread: threading.Thread | None = None
_CATALOG_REFRESH_WAIT_SECONDS_ENV = (
    "LENZ_IP21_CATALOG_REFRESH_WAIT_SECONDS"
)
_DEFAULT_CATALOG_REFRESH_WAIT_SECONDS = 190.0
_CATALOG_REFRESH_POLL_SECONDS = 0.1


def _is_numeric_map(map_name: str) -> bool:
    return historian_map_is_numeric(map_name)


def _load_private_environment() -> Path:
    env_path = Path(
        os.environ.get("LENZ_IP21_ENV", str(IP21_ENV_PATH))
    ).expanduser()
    if not env_path.exists():
        raise LiveIP21Unavailable(
            f"LENZ IP.21 settings were not found at {env_path}."
        )
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key:
            os.environ.setdefault(key, value.strip())
    return env_path


def _live_module():
    _load_private_environment()
    try:
        from .aspen_bridge import live_historian
    except Exception as exc:  # noqa: BLE001
        raise LiveIP21Unavailable(
            f"Could not load LENZ's bundled read-only IP.21 bridge: {exc}"
        ) from exc
    return live_historian


def status() -> dict[str, object]:
    module = _live_module()
    payload = module.live_historian_status()
    if not payload.get("available"):
        raise LiveIP21Unavailable(str(payload.get("reason") or "Live Aspen IP.21 is unavailable."))
    return payload


def _powershell_path() -> Path:
    _load_private_environment()
    value = os.environ.get(
        "LENZ_IP21_POWERSHELL32",
        r"C:\Windows\SysWOW64\WindowsPowerShell\v1.0\powershell.exe",
    )
    path = Path(value).expanduser()
    if not path.exists():
        raise LiveIP21Unavailable(f"32-bit PowerShell was not found at {path}.")
    return path


def _connection_string() -> str:
    _load_private_environment()
    value = os.environ.get("LENZ_IP21_CONNECTION_STRING", "").strip()
    if not value:
        raise LiveIP21Unavailable(
            "The live IP.21 connection string is not configured in LENZ."
        )
    return value


def _catalog_script() -> str:
    candidate_ps = ", ".join(json.dumps(value) for value in CATALOG_MAP_TABLES)
    return rf"""
$ErrorActionPreference = "Stop"
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$connection = New-Object System.Data.Odbc.OdbcConnection([string]$payload.connectionString)
$output = New-Object System.Collections.Generic.List[object]
$errors = New-Object System.Collections.Generic.List[string]
$seen = @{{}}
$candidateMaps = @({candidate_ps})

function Test-SafeIdentifier([string]$Value) {{
  return -not [string]::IsNullOrWhiteSpace($Value) -and $Value -match '^[A-Za-z_][A-Za-z0-9_]*$'
}}

try {{
  $connection.Open()
  foreach ($mapTable in $candidateMaps) {{
    if (-not (Test-SafeIdentifier $mapTable)) {{ continue }}
    try {{
      $mapCommand = $connection.CreateCommand()
      $mapCommand.CommandText = "SELECT * FROM $mapTable"
      $mapCommand.CommandTimeout = 30
      $mapReader = $mapCommand.ExecuteReader([System.Data.CommandBehavior]::SingleRow)
      if (-not $mapReader.Read()) {{ $mapReader.Close(); $mapCommand.Dispose(); continue }}
      # Use the stable SQLplus table identity. IP.21 accepts map names
      # case-insensitively, and saved LENZ definitions use this form.
      $mapName = [string]$mapTable
      $definition = [string]$mapReader["MAP_DefinitionRecord"]
      $descriptionColumn = [string]$mapReader["MAP_Description"]
      $unitsColumn = [string]$mapReader["MAP_Units"]
      $historyArea = [string]$mapReader["MAP_HistoryArea"]
      $mapReader.Close()
      $mapCommand.Dispose()
      if (-not (Test-SafeIdentifier $definition)) {{ continue }}
      $tagCommand = $connection.CreateCommand()
      $selectColumns = New-Object System.Collections.Generic.List[string]
      [void]$selectColumns.Add("NAME")
      $historyIndex = -1
      $descriptionIndex = -1
      $unitsIndex = -1
      # The map's history-area count tells us whether that exact map exists for
      # a definition. This avoids offering a PV/SP/mode identity that IP.21
      # cannot actually read.
      if (-not [string]::IsNullOrWhiteSpace($historyArea) -and $historyArea -match '^[A-Za-z0-9_#]+$') {{
        $historyIndex = $selectColumns.Count
        [void]$selectColumns.Add($historyArea)
      }}
      if (Test-SafeIdentifier $descriptionColumn) {{
        $descriptionIndex = $selectColumns.Count
        [void]$selectColumns.Add($descriptionColumn)
      }}
      if (Test-SafeIdentifier $unitsColumn) {{
        $unitsIndex = $selectColumns.Count
        [void]$selectColumns.Add($unitsColumn)
      }}
      $tagCommand.CommandText = "SELECT " + ($selectColumns -join ", ") + " FROM $definition"
      $tagCommand.CommandTimeout = 60
      $tagReader = $tagCommand.ExecuteReader()
      while ($tagReader.Read()) {{
        $tag = [string]$tagReader.GetValue(0)
        if ([string]::IsNullOrWhiteSpace($tag) -or $tag -match '^D-') {{ continue }}
        if ($historyIndex -ge 0) {{
          $historyCount = 0
          try {{ $historyCount = [int]$tagReader.GetValue($historyIndex) }} catch {{}}
          if ($historyCount -le 0) {{ continue }}
        }}
        $key = ("{{0}}|{{1}}|{{2}}" -f [string]$payload.server, $mapName, $tag).ToUpperInvariant()
        if ($seen.ContainsKey($key)) {{ continue }}
        $seen[$key] = $true
        $description = ""
        if ($descriptionIndex -ge 0 -and -not $tagReader.IsDBNull($descriptionIndex)) {{
          $description = [string]$tagReader.GetValue($descriptionIndex)
        }}
        $area = ""
        $units = ""
        if ($unitsIndex -ge 0 -and -not $tagReader.IsDBNull($unitsIndex)) {{
          $units = [string]$tagReader.GetValue($unitsIndex)
        }}
        $output.Add([pscustomobject]@{{
          tag = $tag
          server = [string]$payload.server
          map = $mapName
          area = $area
          description = $description
          units = $units
        }})
      }}
      $tagReader.Close()
      $tagCommand.Dispose()
    }} catch {{
      $errors.Add("$mapTable`: $($_.Exception.Message)")
      [Console]::Error.WriteLine("$mapTable`: $($_.Exception.Message)")
      continue
    }}
  }}
  if ($output.Count -eq 0) {{
    throw "IP.21 did not return any tag definitions. $($errors -join ' | ')"
  }}
  [Console]::Out.Write(($output | ConvertTo-Json -Depth 4 -Compress))
}} finally {{
  if ($connection.State -eq [System.Data.ConnectionState]::Open) {{ $connection.Close() }}
  $connection.Dispose()
}}
""".strip()


def _bridge_catalog_tags(server: str) -> list[TagIdentity]:
    """Compatibility hook for tests; LENZ owns its catalog cache."""
    return []


def _read_live_catalog() -> list[TagIdentity]:
    status()
    server = os.environ.get("LENZ_IP21_SERVER", DEFAULT_SERVER).strip() or DEFAULT_SERVER
    encoded = base64.b64encode(_catalog_script().encode("utf-16-le")).decode("ascii")
    command = [
        str(_powershell_path()),
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        encoded,
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            command,
            input=json.dumps({"connectionString": _connection_string(), "server": server}),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=180,
            creationflags=creationflags,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        fallback = _bridge_catalog_tags(server)
        if fallback:
            return fallback
        raise LiveIP21Unavailable(
            f"Could not read the live IP.21 tag list: {exc}"
        ) from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "unknown catalog error").strip()
        fallback = _bridge_catalog_tags(server)
        if fallback:
            return fallback
        raise LiveIP21Unavailable(
            f"Could not read the live IP.21 tag list: {detail[-1200:]}"
        )
    raw = completed.stdout.strip()
    if not raw:
        return _bridge_catalog_tags(server)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        fallback = _bridge_catalog_tags(server)
        if fallback:
            return fallback
        raise LiveIP21Unavailable(
            "IP.21 returned an unreadable tag list."
        ) from exc
    if isinstance(payload, dict):
        payload = [payload]
    tags = [
        TagIdentity(
            tag=str(item.get("tag") or "").strip(),
            server=str(item.get("server") or server).strip(),
            map_name=str(item.get("map") or "").strip(),
            area=str(item.get("area") or "").strip(),
            description=str(item.get("description") or "").strip(),
            units=str(item.get("units") or "").strip(),
            numeric=_is_numeric_map(str(item.get("map") or "")),
        )
        for item in payload
        if isinstance(item, dict) and item.get("tag") and item.get("map")
    ]
    return sorted(tags, key=lambda item: (item.tag.casefold(), item.server.casefold(), item.map_name.casefold()))


def _catalog_refresh_wait_seconds() -> float:
    try:
        value = float(
            os.environ.get(
                _CATALOG_REFRESH_WAIT_SECONDS_ENV,
                str(_DEFAULT_CATALOG_REFRESH_WAIT_SECONDS),
            )
        )
    except ValueError:
        return _DEFAULT_CATALOG_REFRESH_WAIT_SECONDS
    return min(max(value, 0.1), 300.0)


def _save_catalog(tags: Sequence[TagIdentity]) -> None:
    if not tags:
        return
    try:
        write_catalog_cache(tags)
    except (OSError, ValueError):
        # Caching is an optimization; a valid live catalog remains usable.
        pass


def _refresh_catalog_as_owner(
    *,
    force_refresh: bool,
) -> list[TagIdentity]:
    if not force_refresh:
        cached = read_catalog_cache(require_fresh=True)
        if cached is not None:
            return list(cached.tags)
    try:
        tags = _read_live_catalog()
    except LiveIP21Unavailable:
        stale = read_catalog_cache(require_fresh=False)
        if stale is not None:
            return list(stale.tags)
        raise
    _save_catalog(tags)
    return tags


def _refresh_catalog_singleflight(
    *,
    force_refresh: bool,
) -> list[TagIdentity]:
    """Refresh once across all LENZ processes.

    A caller with no usable catalog waits for the current owner. If that owner
    exits without producing a catalog, one waiter can acquire the lease and
    retry while the remaining callers continue waiting.
    """
    deadline = time.monotonic() + _catalog_refresh_wait_seconds()
    while True:
        with catalog_refresh_lease() as acquired:
            if acquired:
                return _refresh_catalog_as_owner(
                    force_refresh=force_refresh
                )

        while (
            catalog_refresh_in_progress()
            and time.monotonic() < deadline
        ):
            time.sleep(_CATALOG_REFRESH_POLL_SECONDS)

        refreshed = read_catalog_cache(require_fresh=True)
        if refreshed is not None:
            return list(refreshed.tags)
        stale = read_catalog_cache(require_fresh=False)
        if stale is not None:
            return list(stale.tags)
        if time.monotonic() >= deadline:
            raise LiveIP21Unavailable(
                "Another LENZ window is still refreshing the shared "
                "IP.21 tag catalog. Please retry after that refresh finishes."
            )


def _background_catalog_refresh() -> None:
    try:
        with catalog_refresh_lease() as acquired:
            if not acquired:
                return
            if read_catalog_cache(require_fresh=True) is not None:
                return
            _refresh_catalog_as_owner(force_refresh=True)
    except (LiveIP21Unavailable, OSError, ValueError):
        # The last valid catalog remains available. A later section or launch
        # can safely request another refresh.
        pass
    finally:
        global _catalog_refresh_thread
        with _catalog_refresh_guard:
            if _catalog_refresh_thread is threading.current_thread():
                _catalog_refresh_thread = None


def _schedule_catalog_refresh() -> bool:
    global _catalog_refresh_thread
    with _catalog_refresh_guard:
        if (
            _catalog_refresh_thread is not None
            and _catalog_refresh_thread.is_alive()
        ):
            return True
        thread = threading.Thread(
            target=_background_catalog_refresh,
            name="LENZ-IP21-catalog-refresh",
            daemon=True,
        )
        _catalog_refresh_thread = thread
        try:
            thread.start()
        except RuntimeError:
            _catalog_refresh_thread = None
            return False
    return True


def list_tags(*, force_refresh: bool = False) -> list[TagIdentity]:
    """Return shared tags immediately while one process refreshes as needed."""
    if force_refresh:
        return _refresh_catalog_singleflight(force_refresh=True)
    cached = read_catalog_cache(require_fresh=True)
    if cached is not None:
        return list(cached.tags)
    stale = read_catalog_cache(require_fresh=False)
    if stale is not None:
        _schedule_catalog_refresh()
        return list(stale.tags)
    return _refresh_catalog_singleflight(force_refresh=False)


def ensure_live_connection(tags: Sequence[TagIdentity]) -> bool:
    """Validate history once per short cache window.

    Returns True when a launcher or another section already performed the
    validation, and False when this call performed it.
    """
    # Validation freshness is shared on disk, while the expensive Aspen COM
    # worker is process-local. Always start the worker for this child process
    # before consulting the shared validation timestamp.
    status()
    if validation_is_fresh():
        return True
    validate_history_connection(tags)
    try:
        mark_catalog_validated()
    except OSError:
        pass
    return False


def warm_live_ip21(
    fallback_tags: Sequence[TagIdentity] = (),
) -> LiveIP21WarmResult:
    """Warm the shared catalog and bounded history validation for child apps."""
    # Start this process's Aspen reader even when another process already
    # populated and validated the shared tag catalog.
    status()
    module = _live_module()
    config = module.live_historian_config()
    local_warm_ready = True
    if config.transport == "process-data":
        from .aspen_bridge.process_data_sidecar import warm_process_data_sidecar

        warm_servers = [
            value.strip()
            for value in os.environ.get(
                "LENZ_IP21_WARM_SERVERS",
                DEFAULT_SERVER,
            ).split(",")
            if value.strip()
        ]
        local_warm_ready = warm_process_data_sidecar(
            powershell=config.powershell32,
            pool_size=config.sidecar_pool_size,
            servers=warm_servers,
            timeout_seconds=config.timeout_seconds,
            wait=True,
        )
    cached = read_catalog_cache(require_fresh=True)
    if cached is not None:
        tags = list(cached.tags)
        catalog_from_cache = True
        catalog_stale = False
        refresh_requested = False
    else:
        stale = read_catalog_cache(require_fresh=False)
        if stale is not None:
            tags = list(stale.tags)
            catalog_from_cache = True
            catalog_stale = True
            refresh_requested = _schedule_catalog_refresh()
        else:
            tags = list_tags(force_refresh=True)
            catalog_from_cache = False
            catalog_stale = False
            refresh_requested = False
    validation_from_cache = ensure_live_connection(tags or fallback_tags)
    if not local_warm_ready:
        validate_history_connection(tags or fallback_tags)
        validation_from_cache = False
    return LiveIP21WarmResult(
        tags=tuple(tags),
        catalog_from_cache=catalog_from_cache,
        validation_from_cache=validation_from_cache,
        catalog_stale=catalog_stale,
        catalog_refresh_requested=refresh_requested,
    )


def _as_utc_iso(value: datetime) -> str:
    aware = value.replace(tzinfo=PLANT_TIME_ZONE) if value.tzinfo is None else value
    return aware.astimezone(ZoneInfo("UTC")).isoformat()


def _as_plant_naive(value: object) -> datetime:
    text = str(value or "").strip()
    parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(PLANT_TIME_ZONE).replace(tzinfo=None)


def _numeric(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return float(value) if isinstance(value, bool) else None
    try:
        number = float(str(value).replace(",", "").strip())
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _chunks(
    start: datetime,
    end: datetime,
    minutes: int,
    *,
    sample_seconds: int = LIVE_SAMPLE_SECONDS,
) -> Iterator[tuple[datetime, datetime]]:
    cursor = start
    step = timedelta(minutes=max(1, minutes))
    while cursor <= end:
        chunk_end = min(end, cursor + step)
        yield cursor, chunk_end
        if chunk_end >= end:
            break
        # Adjacent requests overlap at their boundary. The de-duplication in
        # iter_history removes the repeated boundary sample, while the overlap
        # prevents sub-minute discrete transitions from falling into a gap.
        cursor = chunk_end


def iter_history(
    tags: Sequence[TagIdentity],
    start: datetime,
    end: datetime,
    *,
    sample_seconds: int = LIVE_SAMPLE_SECONDS,
    progress_callback: Callable[[int, int], None] | None = None,
) -> Iterator[tuple[object, ...]]:
    if not tags:
        return
    if start > end:
        raise ValueError("The history start must be before the end.")
    if sample_seconds < 1:
        raise ValueError("The historian sample interval must be positive.")
    module = _live_module()
    config = module.live_historian_config()
    status()
    tag_batch_size = max(
        1,
        min(
            int(
                getattr(
                    config,
                    "max_tags",
                    DEFAULT_HISTORY_TAG_BATCH_SIZE,
                )
            ),
            _environment_int(
                "LENZ_IP21_HISTORY_TAG_BATCH_SIZE",
                DEFAULT_HISTORY_TAG_BATCH_SIZE,
            ),
        ),
    )
    maximum_batch_values = max(
        1_000,
        _environment_int(
            "LENZ_IP21_HISTORY_BATCH_VALUES",
            DEFAULT_HISTORY_BATCH_VALUES,
        ),
    )
    tag_batches = tuple(
        tuple(tags[index : index + tag_batch_size])
        for index in range(0, len(tags), tag_batch_size)
    )
    largest_batch = max(len(batch) for batch in tag_batches)
    value_bounded_minutes = max(
        1,
        int(
            max(1, (maximum_batch_values // largest_batch) - 1)
            * sample_seconds
            / 60
        ),
    )
    max_minutes = min(
        int(config.max_window_minutes),
        7 * 24 * 60,
        value_bounded_minutes,
    )
    metadata = {item.key: item for item in tags}
    casefold_metadata: dict[
        tuple[str, str, str], list[TagIdentity]
    ] = {}
    for item in tags:
        casefold_metadata.setdefault(
            tuple(part.casefold() for part in item.key),
            [],
        ).append(item)
    seen: set[tuple[datetime, tuple[str, str, str]]] = set()
    time_chunks = tuple(
        _chunks(
            start,
            end,
            max_minutes,
            sample_seconds=sample_seconds,
        )
    )
    total_batches = len(time_chunks) * len(tag_batches)
    completed_batches = 0
    for chunk_start, chunk_end in time_chunks:
        for tag_batch in tag_batches:
            completed_batches += 1
            if progress_callback is not None:
                progress_callback(completed_batches, total_batches)
            identities = [
                f"{item.server}|{item.map_name}|{item.tag}"
                for item in tag_batch
            ]
            mappings = [
                {
                    "server": item.server,
                    "map": item.map_name,
                    "tag": item.tag,
                    "area": item.area,
                    "description": item.description,
                    "units": item.units,
                }
                for item in tag_batch
            ]
            payload = module.live_historian_history(
                identities,
                mappings=mappings,
                start=_as_utc_iso(chunk_start),
                end=_as_utc_iso(chunk_end),
                window_minutes=max(1, int((chunk_end - chunk_start).total_seconds() / 60)),
                sample_seconds=sample_seconds,
            )
            if not payload.get("available"):
                raise LiveIP21Unavailable(str(payload.get("reason") or "Live Aspen IP.21 read failed."))
            for result in payload.get("tags") or []:
                if result.get("error"):
                    raise LiveIP21Unavailable(
                        f"{result.get('tag') or result.get('id')}: {result.get('error')}"
                    )
                identity_key = (
                    str(result.get("server") or ""),
                    str(result.get("map") or ""),
                    str(result.get("tag") or ""),
                )
                identity = metadata.get(identity_key)
                if identity is None:
                    folded_key = tuple(part.casefold() for part in identity_key)
                    candidates = casefold_metadata.get(folded_key, [])
                    if not candidates and not identity_key[0]:
                        candidates = [
                            item
                            for item in tags
                            if item.tag.casefold() == folded_key[2]
                            and item.map_name.casefold() == folded_key[1]
                        ]
                    identity = (
                        candidates[0]
                        if len(candidates) == 1
                        else None
                    )
                if identity is None:
                    continue
                points_by_minute: dict[
                    datetime, tuple[datetime, float | str]
                ] = {}
                discrete_points: dict[datetime, float | str] = {}
                is_discrete = historian_map_is_discrete(identity.map_name)
                for point in result.get("series") or []:
                    source_timestamp = _as_plant_naive(
                        point.get("ts") or point.get("t")
                    )
                    timestamp = source_timestamp.replace(second=0, microsecond=0)
                    raw_value = point.get("value")
                    number = _numeric(raw_value)
                    if number is None:
                        value = str(raw_value or "").strip()
                        if not value:
                            continue
                    else:
                        value = number
                    if is_discrete:
                        discrete_points[source_timestamp] = value
                        continue
                    existing = points_by_minute.get(timestamp)
                    if existing is None or source_timestamp >= existing[0]:
                        points_by_minute[timestamp] = (source_timestamp, value)
                visible_points = (
                    (
                        (
                            source_timestamp.replace(second=0, microsecond=0),
                            source_timestamp,
                            discrete_points[source_timestamp],
                        )
                        for source_timestamp in sorted(discrete_points)
                    )
                    if is_discrete
                    else (
                        (timestamp, *points_by_minute[timestamp])
                        for timestamp in sorted(points_by_minute)
                    )
                )
                for timestamp, source_timestamp, value in visible_points:
                    dedupe_timestamp = (
                        source_timestamp if is_discrete else timestamp
                    )
                    key = (dedupe_timestamp, identity.key)
                    if key in seen:
                        continue
                    seen.add(key)
                    yield (
                        timestamp,
                        identity.tag,
                        value,
                        identity.units,
                        identity.area,
                        identity.description,
                        identity.server,
                        identity.map_name,
                        source_timestamp,
                    )


def validate_history_connection(tags: Sequence[TagIdentity]) -> None:
    """Prove that the configured bridge can perform a bounded value read."""
    supported_maps = {value.casefold() for value in CATALOG_MAP_TABLES}
    probe = next(
        (
            item
            for item in tags
            if item.numeric and item.map_name.casefold() in supported_maps
        ),
        None,
    )
    if probe is None:
        raise LiveIP21Unavailable(
            "The live tag catalog did not contain a supported numeric identity to validate."
        )
    end = datetime.now().replace(second=0, microsecond=0)
    # The bridge completes the bounded request before the iterator yields, and
    # a successful connection with no recent values is still a valid result.
    for _row in iter_history(
        [probe],
        end - timedelta(minutes=2),
        end,
        sample_seconds=max(10, LIVE_SAMPLE_SECONDS),
    ):
        pass


def history_rows(
    tags: Sequence[TagIdentity],
    start: datetime,
    end: datetime,
    *,
    sample_seconds: int = LIVE_SAMPLE_SECONDS,
) -> list[tuple[object, ...]]:
    return list(iter_history(tags, start, end, sample_seconds=sample_seconds))


def cancel_pending_history_reads() -> None:
    """Stop this process's persistent Aspen workers to unblock a cancelled read."""
    try:
        module = _live_module()
        config = module.live_historian_config()
        if config.transport == "process-data":
            from .aspen_bridge.process_data_sidecar import (
                shutdown_process_data_sidecar,
            )

            shutdown_process_data_sidecar()
        else:
            from .aspen_bridge.historian_sidecar import (
                shutdown_sidecar_pool,
            )

            shutdown_sidecar_pool()
    except Exception:
        # The repository's cancellation flag and DuckDB interrupt remain the
        # authoritative cancellation mechanisms. Worker shutdown is best effort.
        pass
