from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
from typing import Any, Iterable

from lenz.config import MAX_CONDITIONS, user_config_path
from lenz.formulas import (
    FormulaDefinition,
    SeriesStyle,
    formula_from_dict,
    formula_to_dict,
    normalize_plot_style,
)
from lenz.models import Condition, TagIdentity
from lenz.session_config import safe_session_filename
from lenz.trend_controls import (
    DEFAULT_TREND_INTERVAL_SECONDS,
    trend_interval_seconds,
)

from .analysis import AnalysisMarker, PreprocessCondition


TAG_ANALYSIS_CONFIG_FORMAT = "lenz-tag-analysis"
TAG_ANALYSIS_CONFIG_VERSION = 1
MAX_ANALYSIS_TAGS = 12
MAX_ANALYSIS_MARKERS = 100
MIN_ROLLING_AVERAGE_SAMPLES = 2
MAX_ROLLING_AVERAGE_SAMPLES = 500
MAX_PREPROCESS_LOOKBACK = timedelta(days=7)
SAVED_TAG_ANALYSIS_DIR = user_config_path("saved_tag_analyses")
_VALID_OPERATORS = frozenset({">", ">=", "<", "<=", "=", "!=", "<>"})


@dataclass(frozen=True)
class SeriesVisibility:
    identity: TagIdentity
    visible: bool


@dataclass(frozen=True)
class TagAnalysisConfig:
    name: str
    start_text: str
    end_text: str
    selected_tags: tuple[TagIdentity, ...]
    conditions: tuple[Condition, ...] = ()
    preprocess_conditions: tuple[PreprocessCondition, ...] = ()
    u_value_equipment_ids: tuple[str, ...] = ()
    formulas: tuple[FormulaDefinition, ...] = ()
    markers: tuple[AnalysisMarker, ...] = ()
    reference_marker_index: int | None = None
    sample_seconds: int = DEFAULT_TREND_INTERVAL_SECONDS
    show_rolling_average: bool = True
    rolling_average_samples: int = 15
    connect_discontinuities: bool = False
    chart_visibility: tuple[tuple[str, bool], ...] = ()
    series_visibility: tuple[SeriesVisibility, ...] = ()
    plot_styles: tuple[SeriesStyle, ...] = ()
    saved_at: str = ""


def _identity_to_dict(identity: TagIdentity) -> dict[str, Any]:
    return asdict(identity)


def _identity_from_dict(payload: Any) -> TagIdentity:
    if not isinstance(payload, dict):
        raise ValueError("A saved tag identity is not valid.")
    try:
        return TagIdentity(
            tag=str(payload["tag"]),
            server=str(payload["server"]),
            map_name=str(payload["map_name"]),
            area=str(payload.get("area", "")),
            description=str(payload.get("description", "")),
            units=str(payload.get("units", "")),
            source_kind=str(payload.get("source_kind", "historian")),
            import_id=str(payload.get("import_id", "")),
            numeric=bool(payload.get("numeric", True)),
        )
    except KeyError as exc:
        raise ValueError(
            f"A saved tag identity is missing {exc.args[0]!r}."
        ) from exc


def _condition_to_dict(condition: Condition) -> dict[str, Any]:
    return {
        "identity": _identity_to_dict(condition.identity),
        "operator": condition.operator,
        "value": condition.value,
    }


def _condition_from_dict(payload: Any) -> Condition:
    if not isinstance(payload, dict):
        raise ValueError("A saved condition is not valid.")
    operator = str(payload.get("operator", ""))
    if operator not in _VALID_OPERATORS:
        raise ValueError(
            f"Saved condition operator {operator!r} is not supported."
        )
    try:
        value = float(payload.get("value"))
    except (TypeError, ValueError) as exc:
        raise ValueError("A saved condition value is not numeric.") from exc
    if not math.isfinite(value):
        raise ValueError("A saved condition value is not finite.")
    return Condition(
        identity=_identity_from_dict(payload.get("identity")),
        operator=operator,
        value=value,
    )


def _parse_local_datetime(value: Any, label: str) -> datetime:
    cleaned = str(value or "").strip()
    if not cleaned:
        raise ValueError(f"Saved {label} is missing.")
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"Saved {label} is not a valid date/time."
        ) from exc
    if parsed.utcoffset() is not None:
        raise ValueError(f"Saved {label} must use plant-local time.")
    return parsed


def _validate_config(config: TagAnalysisConfig) -> None:
    if not config.name.strip():
        raise ValueError("Enter a configuration name.")
    start = _parse_local_datetime(config.start_text, "start time")
    end = _parse_local_datetime(config.end_text, "end time")
    if end < start:
        raise ValueError("The saved end time must be on or after the start time.")
    if len(config.selected_tags) + len(config.u_value_equipment_ids) > MAX_ANALYSIS_TAGS:
        raise ValueError(
            f"A tag-analysis configuration can contain at most "
            f"{MAX_ANALYSIS_TAGS} selected tags and U-value trends."
        )
    if len(config.u_value_equipment_ids) != len(
        set(config.u_value_equipment_ids)
    ):
        raise ValueError("Configured U-value exchangers must be unique.")
    condition_count = len(config.conditions) + len(
        config.preprocess_conditions
    )
    if condition_count > MAX_CONDITIONS:
        raise ValueError(
            f"A tag-analysis configuration can contain at most "
            f"{MAX_CONDITIONS} conditions."
        )
    for condition in config.conditions:
        if condition.operator not in _VALID_OPERATORS:
            raise ValueError(
                f"Condition operator {condition.operator!r} is not supported."
            )
        if not math.isfinite(float(condition.value)):
            raise ValueError("A condition value is not finite.")
    for item in config.preprocess_conditions:
        if item.condition.operator not in _VALID_OPERATORS:
            raise ValueError(
                f"Pre-process operator {item.condition.operator!r} "
                "is not supported."
            )
        if not math.isfinite(float(item.condition.value)):
            raise ValueError("A pre-process condition value is not finite.")
        if (
            item.lookback <= timedelta(0)
            or item.lookback > MAX_PREPROCESS_LOOKBACK
        ):
            raise ValueError(
                "A pre-process lookback must be from 1 minute through 7 days."
            )
    if len(config.markers) > MAX_ANALYSIS_MARKERS:
        raise ValueError(
            f"A tag-analysis configuration can contain at most "
            f"{MAX_ANALYSIS_MARKERS} event points."
        )
    for marker in config.markers:
        if not marker.label.strip():
            raise ValueError("Every saved event point needs a label.")
        if marker.time.utcoffset() is not None:
            raise ValueError("Saved event points must use plant-local time.")
        if not isinstance(marker.include_in_excel, bool):
            raise ValueError(
                "Saved event-point Excel visibility must be true or false."
            )
    if config.reference_marker_index is not None and not (
        0 <= config.reference_marker_index < len(config.markers)
    ):
        raise ValueError("The saved reference event is unavailable.")
    trend_interval_seconds(config.sample_seconds)
    if not (
        MIN_ROLLING_AVERAGE_SAMPLES
        <= int(config.rolling_average_samples)
        <= MAX_ROLLING_AVERAGE_SAMPLES
    ):
        raise ValueError(
            "The rolling-average window must be from 2 through 500 samples."
        )
    if not isinstance(config.connect_discontinuities, bool):
        raise ValueError(
            "Connect-discontinuities visibility must be true or false."
        )
    seen_units: set[str] = set()
    for unit, visible in config.chart_visibility:
        cleaned = str(unit).strip()
        if not cleaned:
            raise ValueError("A saved chart visibility entry has no unit.")
        folded = cleaned.casefold()
        if folded in seen_units:
            raise ValueError(
                f"Saved chart visibility repeats unit {cleaned!r}."
            )
        if not isinstance(visible, bool):
            raise ValueError(
                f"Saved visibility for {cleaned!r} must be true or false."
            )
        seen_units.add(folded)
    seen_series: set[tuple[str, str, str]] = set()
    for item in config.series_visibility:
        if item.identity.key in seen_series:
            raise ValueError(
                f"Saved chart visibility repeats series "
                f"{item.identity.tag!r}."
            )
        if not isinstance(item.visible, bool):
            raise ValueError(
                f"Saved visibility for series {item.identity.tag!r} "
                "must be true or false."
            )
        seen_series.add(item.identity.key)
    # Round-trip through the parser to validate formula syntax and variables.
    for formula in config.formulas:
        formula_from_dict(formula_to_dict(formula))
    for item in config.plot_styles:
        normalize_plot_style(item.style)


def _config_to_dict(config: TagAnalysisConfig) -> dict[str, Any]:
    return {
        "format": TAG_ANALYSIS_CONFIG_FORMAT,
        "version": TAG_ANALYSIS_CONFIG_VERSION,
        "name": config.name,
        "saved_at": config.saved_at
        or datetime.now().astimezone().isoformat(timespec="seconds"),
        "time_range": {
            "start": config.start_text,
            "end": config.end_text,
        },
        "selected_tags": [
            _identity_to_dict(identity)
            for identity in config.selected_tags
        ],
        "conditions": [
            _condition_to_dict(condition)
            for condition in config.conditions
        ],
        "preprocess_conditions": [
            {
                "condition": _condition_to_dict(item.condition),
                "lookback_seconds": int(item.lookback.total_seconds()),
            }
            for item in config.preprocess_conditions
        ],
        "u_value_equipment_ids": list(config.u_value_equipment_ids),
        "formulas": [
            formula_to_dict(formula)
            for formula in config.formulas
        ],
        "markers": [
            {
                "label": marker.label,
                "time": marker.time.isoformat(sep=" "),
                "include_in_excel": marker.include_in_excel,
            }
            for marker in config.markers
        ],
        "reference_marker_index": config.reference_marker_index,
        "sample_seconds": trend_interval_seconds(config.sample_seconds),
        "rolling_average": {
            "enabled": config.show_rolling_average,
            "samples": config.rolling_average_samples,
        },
        "connect_discontinuities": config.connect_discontinuities,
        "chart_visibility": {
            unit: visible
            for unit, visible in config.chart_visibility
        },
        "series_visibility": [
            {
                "identity": _identity_to_dict(item.identity),
                "visible": item.visible,
            }
            for item in config.series_visibility
        ],
        "plot_styles": [
            {
                "identity": _identity_to_dict(item.identity),
                "style": normalize_plot_style(item.style),
            }
            for item in config.plot_styles
        ],
    }


def save_tag_analysis_config(
    path: Path,
    config: TagAnalysisConfig,
) -> Path:
    _validate_config(config)
    destination = path.with_suffix(".json")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp")
    temporary.write_text(
        json.dumps(_config_to_dict(config), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(destination)
    return destination


def load_tag_analysis_config(path: Path) -> TagAnalysisConfig:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"Could not read {path.name}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path.name} is not valid JSON.") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("format") != TAG_ANALYSIS_CONFIG_FORMAT
    ):
        raise ValueError(
            f"{path.name} is not a LENZ Tag Analysis configuration."
        )
    version = payload.get("version")
    if version != TAG_ANALYSIS_CONFIG_VERSION:
        raise ValueError(
            f"{path.name} uses Tag Analysis configuration version "
            f"{version!r}; this version supports "
            f"{TAG_ANALYSIS_CONFIG_VERSION}."
        )
    time_range = payload.get("time_range")
    if not isinstance(time_range, dict):
        raise ValueError("The saved configuration has an invalid time range.")
    raw_preprocess = payload.get("preprocess_conditions", ())
    if not isinstance(raw_preprocess, list):
        raise ValueError("Saved pre-process conditions are invalid.")
    preprocess_conditions: list[PreprocessCondition] = []
    for item in raw_preprocess:
        if not isinstance(item, dict):
            raise ValueError("A saved pre-process condition is invalid.")
        try:
            lookback_seconds = int(item.get("lookback_seconds"))
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "A saved pre-process lookback is invalid."
            ) from exc
        preprocess_conditions.append(
            PreprocessCondition(
                _condition_from_dict(item.get("condition")),
                timedelta(seconds=lookback_seconds),
            )
        )
    raw_markers = payload.get("markers", ())
    if not isinstance(raw_markers, list):
        raise ValueError("Saved event points are invalid.")
    markers = tuple(
        AnalysisMarker(
            str(item.get("label", "")).strip(),
            _parse_local_datetime(item.get("time"), "event time"),
            item.get("include_in_excel", True),
        )
        for item in raw_markers
        if isinstance(item, dict)
    )
    if len(markers) != len(raw_markers):
        raise ValueError("A saved event point is invalid.")
    rolling = payload.get("rolling_average", {})
    if not isinstance(rolling, dict):
        raise ValueError("Saved rolling-average settings are invalid.")
    visibility = payload.get("chart_visibility", {})
    if not isinstance(visibility, dict):
        raise ValueError("Saved chart visibility settings are invalid.")
    raw_series_visibility = payload.get("series_visibility", [])
    if not isinstance(raw_series_visibility, list):
        raise ValueError("Saved chart series visibility settings are invalid.")
    series_visibility: list[SeriesVisibility] = []
    for item in raw_series_visibility:
        if not isinstance(item, dict):
            raise ValueError("A saved chart series visibility entry is invalid.")
        series_visibility.append(
            SeriesVisibility(
                _identity_from_dict(item.get("identity")),
                item.get("visible"),
            )
        )
    reference_payload = payload.get("reference_marker_index")
    try:
        reference_index = (
            None
            if reference_payload is None
            else int(reference_payload)
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("The saved reference event is invalid.") from exc
    config = TagAnalysisConfig(
        name=str(payload.get("name", "")).strip() or path.stem,
        start_text=str(time_range.get("start", "")).strip(),
        end_text=str(time_range.get("end", "")).strip(),
        selected_tags=tuple(
            _identity_from_dict(item)
            for item in payload.get("selected_tags", ())
        ),
        conditions=tuple(
            _condition_from_dict(item)
            for item in payload.get("conditions", ())
        ),
        preprocess_conditions=tuple(preprocess_conditions),
        u_value_equipment_ids=tuple(
            str(item).strip()
            for item in payload.get("u_value_equipment_ids", ())
            if str(item).strip()
        ),
        formulas=tuple(
            formula_from_dict(item)
            for item in payload.get("formulas", ())
        ),
        markers=markers,
        reference_marker_index=reference_index,
        sample_seconds=trend_interval_seconds(
            payload.get("sample_seconds", DEFAULT_TREND_INTERVAL_SECONDS)
        ),
        show_rolling_average=bool(rolling.get("enabled", True)),
        rolling_average_samples=int(rolling.get("samples", 15)),
        connect_discontinuities=payload.get(
            "connect_discontinuities",
            False,
        ),
        chart_visibility=tuple(
            (str(unit), visible)
            for unit, visible in visibility.items()
        ),
        series_visibility=tuple(series_visibility),
        plot_styles=tuple(
            SeriesStyle(
                _identity_from_dict(item.get("identity")),
                normalize_plot_style(str(item.get("style", ""))),
            )
            for item in payload.get("plot_styles", ())
            if isinstance(item, dict)
        ),
        saved_at=str(payload.get("saved_at", "")),
    )
    _validate_config(config)
    return config


def tag_analysis_display_name(path: Path) -> str:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        name = str(payload.get("name", "")).strip()
    except (OSError, ValueError, TypeError):
        name = ""
    return name or path.stem


def list_tag_analysis_configs(
    directory: Path = SAVED_TAG_ANALYSIS_DIR,
) -> dict[str, Path]:
    if not directory.exists():
        return {}
    result: dict[str, Path] = {}
    for path in sorted(
        directory.glob("*.json"),
        key=lambda item: item.name.casefold(),
    ):
        label = tag_analysis_display_name(path)
        if label in result:
            label = f"{label} ({path.stem})"
        result[label] = path
    return result


def resolve_config_identities(
    saved: Iterable[TagIdentity],
    available: Iterable[TagIdentity],
) -> tuple[list[TagIdentity], list[TagIdentity]]:
    available_by_key = {
        identity.key: identity
        for identity in available
    }
    resolved: list[TagIdentity] = []
    missing: list[TagIdentity] = []
    seen: set[tuple[str, str, str]] = set()
    for identity in saved:
        current = available_by_key.get(identity.key)
        if current is None:
            missing.append(identity)
        elif current.key not in seen:
            resolved.append(current)
            seen.add(current.key)
    return resolved, missing


def config_path_for_name(
    name: str,
    directory: Path = SAVED_TAG_ANALYSIS_DIR,
) -> Path:
    return directory / safe_session_filename(name)
