from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
USER_CONFIG_DIR_ENV = "LENZ_USER_CONFIG_DIR"
USER_CONFIG_ROOT = PROJECT_ROOT / ".lenz"
IP21_ENV_PATH = Path(
    os.environ.get(
        "LENZ_IP21_ENV",
        str(PROJECT_ROOT / "config" / "ip21.env"),
    )
).expanduser()

MAX_CONDITIONS = 200
MAX_SELECTED_TAGS = 500
PREVIEW_ROW_LIMIT = 5_000
MAX_CHART_PREVIEW_POINTS = 60_000
MAX_CHART_POINTS_PER_SERIES = 5_000
MIN_CHART_POINTS_PER_SERIES = 100
EXCEL_DATA_ROWS_PER_SHEET = 1_048_575
MAX_EXCEL_EXPORT_ROWS = 5_000_000
FETCH_BATCH_SIZE = 25_000
MAX_IMPORT_SOURCE_ROWS = 250_000
MAX_IMPORT_FIELDS = 500
MAX_IMPORT_VALUES = 1_000_000
MAX_FORMULA_INPUT_VALUES = 1_000_000
LIVE_SAMPLE_SECONDS = 60
SNAPSHOT_MODE_ENV = "LENZ_USE_SNAPSHOT"
SNAPSHOT_DB_PATH_ENV = "LENZ_SNAPSHOT_DB"
DEFAULT_SNAPSHOT_DB_PATH = PROJECT_ROOT / "data" / "ip21.duckdb"
SYNTHETIC_TEST_MODE_ENV = "LENZ_USE_SYNTHETIC_DATA"
DEFAULT_SYNTHETIC_DB_PATH = PROJECT_ROOT / "data" / "synthetic_ip21.duckdb"
LIVE_MODE_ENV = "LENZ_USE_LIVE_IP21"


def _bounded_positive_int_environment(
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


# A live query is materialized in memory before it is summarized and plotted.
# Bound that working set so an accidental multi-week/all-tag request cannot
# exhaust workstation memory. Local processing has no deadline by default;
# users retain an explicit Cancel action throughout the operation.
MAX_LIVE_QUERY_VALUES = _bounded_positive_int_environment(
    "LENZ_MAX_LIVE_QUERY_VALUES",
    1_000_000,
    minimum=10_000,
    maximum=10_000_000,
)
LOCAL_QUERY_TIMEOUT_SECONDS = _bounded_positive_int_environment(
    "LENZ_LOCAL_QUERY_TIMEOUT_SECONDS",
    0,
    minimum=0,
    maximum=3_600,
)


def user_config_path(*parts: str, default_root: Path | None = None) -> Path:
    """Return a writable configuration path, honoring the QA/user override."""
    configured = os.environ.get(USER_CONFIG_DIR_ENV, "").strip()
    root = (
        Path(configured).expanduser()
        if configured
        else (default_root or USER_CONFIG_ROOT)
    )
    return root.joinpath(*parts)


@dataclass(frozen=True)
class SourceSpec:
    key: str
    label: str
    path: Path | None
    table: str
    timestamp_column: str
    value_column: str
    has_row_metadata: bool
    units_column: str | None
    kind: str = "duckdb"


def _enabled(value: str | None) -> bool:
    return (value or "").strip().casefold() in {"1", "true", "yes", "on"}


def default_source() -> SourceSpec:
    """Use the fictional demo unless another source is explicitly selected."""
    snapshot_mode = _enabled(os.environ.get(SNAPSHOT_MODE_ENV))
    live_mode = _enabled(os.environ.get(LIVE_MODE_ENV))
    synthetic_mode = _enabled(os.environ.get(SYNTHETIC_TEST_MODE_ENV)) or not (
        snapshot_mode or live_mode
    )
    if synthetic_mode or snapshot_mode:
        configured_path = (
            os.environ.get(SNAPSHOT_DB_PATH_ENV, "").strip()
            or str(
                DEFAULT_SYNTHETIC_DB_PATH
                if synthetic_mode
                else DEFAULT_SNAPSHOT_DB_PATH
            )
        )
        path = Path(configured_path).expanduser()
        return SourceSpec(
            key="active",
            label=(
                "LENZ demo historian (synthetic)"
                if synthetic_mode
                else "Local historian snapshot (read-only)"
            ),
            path=path,
            table="ip21_history_rollup_1min",
            timestamp_column="time_stamp",
            value_column="value",
            has_row_metadata=True,
            units_column="units",
        )
    return SourceSpec(
        key="live",
        label="Live Aspen IP.21 (read-only)",
        path=None,
        table="live_history",
        timestamp_column="time_stamp",
        value_column="value",
        has_row_metadata=True,
        units_column="units",
        kind="live-ip21",
    )


SOURCES = {"live": default_source()}
