from __future__ import annotations

import json
import math
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from .config import (
    MAX_CONDITIONS,
    MAX_IMPORT_FIELDS,
    MAX_IMPORT_VALUES,
    MAX_SELECTED_TAGS,
    user_config_path,
)
from .models import (
    CONDITION_MATCH_ALL,
    Condition,
    ImportedRow,
    TagIdentity,
    TransientImport,
    normalize_condition_match_mode,
)
from .formulas import (
    FormulaDefinition,
    SeriesStyle,
    formula_from_dict,
    formula_to_dict,
    normalize_plot_style,
)
from .trend_controls import (
    DEFAULT_TREND_INTERVAL_SECONDS,
    trend_interval_seconds,
)
from .tag_analysis.analysis import PreprocessCondition


SESSION_FORMAT = "lenz-session"
SESSION_VERSION = 4
SAVED_SESSION_DIR = user_config_path("saved_sessions")
_VALID_OPERATORS = frozenset({">", ">=", "<", "<=", "=", "!=", "<>"})


@dataclass(frozen=True)
class SessionConfig:
    name: str
    source_label: str
    start_text: str
    end_text: str
    selected_tags: tuple[TagIdentity, ...]
    conditions: tuple[Condition, ...]
    imports: tuple[TransientImport, ...]
    preprocess_conditions: tuple[PreprocessCondition, ...] = ()
    sample_seconds: int = DEFAULT_TREND_INTERVAL_SECONDS
    u_value_equipment_ids: tuple[str, ...] = ()
    formulas: tuple[FormulaDefinition, ...] = ()
    plot_styles: tuple[SeriesStyle, ...] = ()
    saved_at: str = ""
    condition_match_mode: str = CONDITION_MATCH_ALL


def safe_session_filename(name: str) -> str:
    cleaned = re.sub(r"[^\w .-]+", "_", str(name or ""), flags=re.UNICODE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        raise ValueError("Enter a configuration name.")
    return f"{cleaned[:100]}.json"


def session_display_name(path: Path) -> str:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        name = str(payload.get("name", "")).strip()
    except (OSError, ValueError, TypeError):
        name = ""
    return name or path.stem


def list_session_configs(
    directory: Path = SAVED_SESSION_DIR,
) -> dict[str, Path]:
    if not directory.exists():
        return {}
    result: dict[str, Path] = {}
    for path in sorted(directory.glob("*.json"), key=lambda item: item.name.casefold()):
        label = session_display_name(path)
        if label in result:
            label = f"{label} ({path.stem})"
        result[label] = path
    return result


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
        raise ValueError(f"A saved tag identity is missing {exc.args[0]!r}.") from exc


def _parse_saved_datetime(value: Any, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise ValueError(f"Saved {label} is not a valid date/time.") from exc
    if parsed.utcoffset() is not None:
        raise ValueError(f"Saved {label} must use plant-local time.")
    return parsed


def _import_to_dict(item: TransientImport) -> dict[str, Any]:
    tag_indexes = {tag.key: index for index, tag in enumerate(item.tags)}
    rows: list[dict[str, Any]] = []
    for row in item.rows:
        try:
            tag_index = tag_indexes[row.identity.key]
        except KeyError as exc:
            raise ValueError(
                f"Data source {item.name!r} has a value without a matching field."
            ) from exc
        rows.append(
            {
                "time_stamp": row.time_stamp.isoformat(sep=" "),
                "source_time": row.source_time.isoformat(sep=" "),
                "tag_index": tag_index,
                "value_text": row.value_text,
                "value_num": row.value_num,
            }
        )
    return {
        "import_id": item.import_id,
        "kind": item.kind,
        "name": item.name,
        # Keep only the file name. Full local paths often contain user or
        # facility details and are not needed because values are embedded.
        "original_file": Path(item.original_path).name if item.original_path else "",
        "timestamp_column": item.timestamp_column,
        "source_rows": item.source_rows,
        "skipped_source_rows": item.skipped_source_rows,
        "tags": [_identity_to_dict(tag) for tag in item.tags],
        "rows": rows,
    }


def _import_from_dict(payload: Any) -> TransientImport:
    if not isinstance(payload, dict):
        raise ValueError("A saved imported dataset is not valid.")
    tags = tuple(_identity_from_dict(item) for item in payload.get("tags", ()))
    if not tags:
        raise ValueError("A saved imported dataset has no fields.")
    if len(tags) > MAX_IMPORT_FIELDS:
        raise ValueError(
            f"A saved imported dataset exceeds the {MAX_IMPORT_FIELDS:,}-field limit."
        )
    row_payloads = payload.get("rows", ())
    if not isinstance(row_payloads, list):
        raise ValueError("A saved imported dataset has invalid rows.")
    if len(row_payloads) > MAX_IMPORT_VALUES:
        raise ValueError(
            f"A saved imported dataset exceeds the {MAX_IMPORT_VALUES:,}-value limit."
        )

    rows: list[ImportedRow] = []
    for row_payload in row_payloads:
        if not isinstance(row_payload, dict):
            raise ValueError("A saved imported value is not valid.")
        try:
            tag_index = int(row_payload["tag_index"])
            if tag_index < 0:
                raise IndexError
            identity = tags[tag_index]
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise ValueError(
                "A saved imported value refers to an unavailable field."
            ) from exc
        value_num_payload = row_payload.get("value_num")
        value_num = None if value_num_payload is None else float(value_num_payload)
        if value_num is not None and not math.isfinite(value_num):
            raise ValueError("A saved imported numeric value is not finite.")
        rows.append(
            ImportedRow(
                time_stamp=_parse_saved_datetime(
                    row_payload.get("time_stamp"), "aligned data time"
                ),
                identity=identity,
                value_text=str(row_payload.get("value_text", "")),
                value_num=value_num,
                source_time=_parse_saved_datetime(
                    row_payload.get("source_time"), "source data time"
                ),
            )
        )
    if not rows:
        raise ValueError("A saved imported dataset has no values.")

    import_id = str(payload.get("import_id", "")).strip()
    if not import_id:
        raise ValueError("A saved imported dataset has no identifier.")
    if any(tag.import_id != import_id for tag in tags):
        raise ValueError("A saved imported dataset has inconsistent identifiers.")
    return TransientImport(
        import_id=import_id,
        kind=str(payload.get("kind", "data")),
        name=str(payload.get("name", "")).strip() or "Saved data",
        original_path="",
        timestamp_column=str(payload.get("timestamp_column", "Date")),
        source_rows=max(1, int(payload.get("source_rows", len(rows)))),
        tags=tags,
        rows=tuple(rows),
        skipped_source_rows=max(0, int(payload.get("skipped_source_rows", 0))),
    )


def _session_to_dict(session: SessionConfig) -> dict[str, Any]:
    return {
        "format": SESSION_FORMAT,
        "version": SESSION_VERSION,
        "name": session.name,
        "saved_at": session.saved_at
        or datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_label": session.source_label,
        "time_range": {
            "start": session.start_text,
            "end": session.end_text,
        },
        "sample_seconds": trend_interval_seconds(session.sample_seconds),
        "condition_match_mode": normalize_condition_match_mode(
            session.condition_match_mode
        ),
        "selected_tags": [
            _identity_to_dict(identity) for identity in session.selected_tags
        ],
        "conditions": [
            {
                "identity": _identity_to_dict(condition.identity),
                "operator": condition.operator,
                "value": condition.value,
            }
            for condition in session.conditions
        ],
        "preprocess_conditions": [
            {
                "identity": _identity_to_dict(item.condition.identity),
                "operator": item.condition.operator,
                "value": item.condition.value,
                "lookback_seconds": int(item.lookback.total_seconds()),
            }
            for item in session.preprocess_conditions
        ],
        "imports": [_import_to_dict(item) for item in session.imports],
        "u_value_equipment_ids": list(session.u_value_equipment_ids),
        "formulas": [formula_to_dict(item) for item in session.formulas],
        "plot_styles": [
            {
                "identity": _identity_to_dict(item.identity),
                "style": normalize_plot_style(item.style),
            }
            for item in session.plot_styles
        ],
    }


def save_session_config(path: Path, session: SessionConfig) -> Path:
    if not session.name.strip():
        raise ValueError("Enter a configuration name.")
    if len(session.selected_tags) > MAX_SELECTED_TAGS:
        raise ValueError(
            f"A configuration can contain at most {MAX_SELECTED_TAGS:,} selected tags."
        )
    if len(session.conditions) + len(session.preprocess_conditions) > MAX_CONDITIONS:
        raise ValueError(
            f"A configuration can contain at most {MAX_CONDITIONS:,} conditions."
        )
    normalize_condition_match_mode(session.condition_match_mode)
    for item in session.preprocess_conditions:
        if item.condition.operator not in _VALID_OPERATORS:
            raise ValueError(
                f"Pre-process operator {item.condition.operator!r} is not supported."
            )
        if not math.isfinite(item.condition.value):
            raise ValueError("A pre-process condition value must be finite.")
        if not timedelta(minutes=1) <= item.lookback <= timedelta(days=7):
            raise ValueError(
                "A pre-process lookback must be from 1 minute through 7 days."
            )
    if len(session.u_value_equipment_ids) != len(
        set(session.u_value_equipment_ids)
    ):
        raise ValueError("Configured U-value exchangers must be unique.")
    trend_interval_seconds(session.sample_seconds)
    payload = _session_to_dict(session)
    path = path.with_suffix(".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)
    return path


def load_session_config(path: Path) -> SessionConfig:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(f"Could not read {path.name}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path.name} is not valid JSON.") from exc
    if not isinstance(payload, dict) or payload.get("format") != SESSION_FORMAT:
        raise ValueError(f"{path.name} is not a LENZ configuration.")
    version = payload.get("version")
    if version not in (1, 2, 3, SESSION_VERSION):
        raise ValueError(
            f"{path.name} uses configuration version {version!r}; "
            f"this LENZ version supports {SESSION_VERSION}."
        )

    selected_tags = tuple(
        _identity_from_dict(item) for item in payload.get("selected_tags", ())
    )
    if len(selected_tags) > MAX_SELECTED_TAGS:
        raise ValueError(
            f"The saved configuration exceeds the {MAX_SELECTED_TAGS:,}-tag limit."
        )
    conditions: list[Condition] = []
    for item in payload.get("conditions", ()):
        if not isinstance(item, dict):
            raise ValueError("A saved condition is not valid.")
        operator = str(item.get("operator", ""))
        if operator not in _VALID_OPERATORS:
            raise ValueError(f"Saved condition operator {operator!r} is not supported.")
        value = float(item.get("value"))
        if not math.isfinite(value):
            raise ValueError("A saved condition value is not finite.")
        conditions.append(
            Condition(
                identity=_identity_from_dict(item.get("identity")),
                operator=operator,
                value=value,
            )
        )
    if len(conditions) > MAX_CONDITIONS:
        raise ValueError(
            f"The saved configuration exceeds the {MAX_CONDITIONS:,}-condition limit."
        )
    preprocess_conditions: list[PreprocessCondition] = []
    for item in payload.get("preprocess_conditions", ()):
        if not isinstance(item, dict):
            raise ValueError("A saved pre-process condition is not valid.")
        operator = str(item.get("operator", ""))
        if operator not in _VALID_OPERATORS:
            raise ValueError(
                f"Saved pre-process operator {operator!r} is not supported."
            )
        value = float(item.get("value"))
        lookback_seconds = int(item.get("lookback_seconds", 0))
        if not math.isfinite(value):
            raise ValueError("A saved pre-process value is not finite.")
        if not 60 <= lookback_seconds <= 7 * 24 * 60 * 60:
            raise ValueError(
                "A saved pre-process lookback must be from 1 minute through 7 days."
            )
        preprocess_conditions.append(
            PreprocessCondition(
                Condition(
                    identity=_identity_from_dict(item.get("identity")),
                    operator=operator,
                    value=value,
                ),
                timedelta(seconds=lookback_seconds),
            )
        )
    if len(conditions) + len(preprocess_conditions) > MAX_CONDITIONS:
        raise ValueError(
            f"The saved configuration exceeds the {MAX_CONDITIONS:,}-condition limit."
        )
    time_range = payload.get("time_range", {})
    if not isinstance(time_range, dict):
        raise ValueError("The saved configuration has an invalid time range.")
    start_text = str(time_range.get("start", "")).strip()
    end_text = str(time_range.get("end", "")).strip()
    if not start_text or not end_text:
        raise ValueError("The saved configuration has no complete time range.")
    imports = tuple(
        _import_from_dict(item) for item in payload.get("imports", ())
    )
    import_ids: set[str] = set()
    import_tag_keys: set[tuple[str, str, str]] = set()
    for item in imports:
        if item.import_id in import_ids:
            raise ValueError("A saved configuration contains duplicate data identifiers.")
        import_ids.add(item.import_id)
        for tag in item.tags:
            if tag.key in import_tag_keys:
                raise ValueError(
                    "A saved configuration contains duplicate imported fields."
                )
            import_tag_keys.add(tag.key)

    return SessionConfig(
        name=str(payload.get("name", "")).strip() or path.stem,
        source_label=str(payload.get("source_label", "")).strip(),
        start_text=start_text,
        end_text=end_text,
        selected_tags=selected_tags,
        conditions=tuple(conditions),
        imports=imports,
        preprocess_conditions=tuple(preprocess_conditions),
        sample_seconds=trend_interval_seconds(
            payload.get("sample_seconds", DEFAULT_TREND_INTERVAL_SECONDS)
        ),
        u_value_equipment_ids=tuple(
            str(item).strip()
            for item in payload.get("u_value_equipment_ids", ())
            if str(item).strip()
        ),
        formulas=tuple(
            formula_from_dict(item) for item in payload.get("formulas", ())
        ),
        plot_styles=tuple(
            SeriesStyle(
                _identity_from_dict(item.get("identity")),
                normalize_plot_style(str(item.get("style", ""))),
            )
            for item in payload.get("plot_styles", ())
            if isinstance(item, dict)
        ),
        saved_at=str(payload.get("saved_at", "")),
        condition_match_mode=normalize_condition_match_mode(
            payload.get("condition_match_mode", CONDITION_MATCH_ALL)
        ),
    )


def resolve_saved_identities(
    saved: Iterable[TagIdentity],
    available: Iterable[TagIdentity],
) -> tuple[list[TagIdentity], list[TagIdentity]]:
    resolver = SavedIdentityResolver(available)
    resolved: list[TagIdentity] = []
    missing: list[TagIdentity] = []
    seen: set[tuple[str, str, str]] = set()
    for identity in saved:
        current = resolver.resolve(identity)
        if current is None:
            missing.append(identity)
        elif current.key not in seen:
            resolved.append(current)
            seen.add(current.key)
    return resolved, missing


def _casefold_identity_key(identity: TagIdentity) -> tuple[str, str, str]:
    return tuple(part.strip().casefold() for part in identity.key)


def _unique_identity_index(
    identities: Iterable[TagIdentity],
    key_function,
) -> dict[tuple[str, str, str], TagIdentity | None]:
    index: dict[tuple[str, str, str], TagIdentity | None] = {}
    for identity in identities:
        key = key_function(identity)
        if key not in index:
            index[key] = identity
        elif index[key] is not None and index[key].key != identity.key:
            index[key] = None
    return index


class SavedIdentityResolver:
    """Resolve saved historian identities against the current catalog safely."""

    def __init__(self, available: Iterable[TagIdentity]):
        identities = tuple(available)
        self._exact = {identity.key: identity for identity in identities}
        historian = tuple(
            identity
            for identity in identities
            if identity.source_kind == "historian"
        )
        self._casefold = _unique_identity_index(
            historian,
            _casefold_identity_key,
        )

    def resolve(self, saved: TagIdentity) -> TagIdentity | None:
        exact = self._exact.get(saved.key)
        if exact is not None or saved.source_kind != "historian":
            return exact
        return self._casefold.get(_casefold_identity_key(saved))
