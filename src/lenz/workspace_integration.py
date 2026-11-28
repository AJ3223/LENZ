from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping
from uuid import uuid4

from .config import PROJECT_ROOT, SOURCES
from .models import Condition, TagIdentity
from .session_config import (
    SessionConfig,
    load_session_config,
    save_session_config,
)
from .tag_analysis.config import (
    MAX_ANALYSIS_TAGS,
    TagAnalysisConfig,
    load_tag_analysis_config,
    save_tag_analysis_config,
)


WORKSPACE_DIRECTORY_ENV = "LENZ_WORKSPACE_DIRECTORY"
WORKSPACE_OWNER_ENV = "LENZ_WORKSPACE_OWNER"
RETURN_TO_EXPLORE_ENV = "LENZ_RETURN_TO_EXPLORE"

EXPLORE_STATE_FILE = "explore.json"
EVENT_STATE_FILE = "event-analysis.json"
WORKSPACE_MARKER_FILE = ".lenz-workspace"
WORKSPACE_MARKER_TEXT = "LENZ integrated Explore and Event Analysis workspace\n"


def workspace_directory_from_environment(
    environment: Mapping[str, str] | None = None,
) -> Path | None:
    values = os.environ if environment is None else environment
    raw_value = values.get(WORKSPACE_DIRECTORY_ENV, "").strip()
    return Path(raw_value).resolve() if raw_value else None


def environment_flag(
    name: str,
    environment: Mapping[str, str] | None = None,
) -> bool:
    values = os.environ if environment is None else environment
    return values.get(name, "").strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
    }


def create_workspace_directory() -> Path:
    workspace_root = PROJECT_ROOT / ".tmp"
    workspace_root.mkdir(parents=True, exist_ok=True)
    directory = workspace_root / f"lenz-workspace-{uuid4().hex}"
    directory.mkdir()
    (directory / WORKSPACE_MARKER_FILE).write_text(
        WORKSPACE_MARKER_TEXT,
        encoding="utf-8",
    )
    return directory


def cleanup_workspace_directory(directory: Path) -> bool:
    """Remove only the known files from a workspace directory we created."""
    directory = directory.resolve()
    marker = directory / WORKSPACE_MARKER_FILE
    try:
        if marker.read_text(encoding="utf-8") != WORKSPACE_MARKER_TEXT:
            return False
    except OSError:
        return False

    for filename in (EXPLORE_STATE_FILE, EVENT_STATE_FILE):
        path = directory / filename
        try:
            if path.is_file() and not path.is_symlink():
                path.unlink()
        except OSError:
            return False
    try:
        marker.unlink()
        directory.rmdir()
    except OSError:
        return False
    return True


def _explore_path(directory: Path) -> Path:
    return directory / EXPLORE_STATE_FILE


def _event_path(directory: Path) -> Path:
    return directory / EVENT_STATE_FILE


def load_workspace_session(directory: Path) -> SessionConfig:
    return load_session_config(_explore_path(directory))


def load_workspace_event(directory: Path) -> TagAnalysisConfig:
    return load_tag_analysis_config(_event_path(directory))


def _event_compatible(identity: TagIdentity) -> bool:
    return identity.numeric and identity.source_kind in {
        "historian",
        "data",
        "quality",
        "maintenance",
        "manual",
    }


def event_config_from_session(
    session: SessionConfig,
    previous: TagAnalysisConfig | None = None,
) -> TagAnalysisConfig:
    selected_tags = tuple(
        identity
        for identity in session.selected_tags
        if _event_compatible(identity)
    )
    if len(selected_tags) > MAX_ANALYSIS_TAGS:
        raise ValueError(
            f"Event Analysis supports up to {MAX_ANALYSIS_TAGS} historian tags. "
            "Remove a few selected tags in Explore, then try again."
        )
    conditions = tuple(
        condition
        for condition in session.conditions
        if _event_compatible(condition.identity)
    )
    previous = previous or TagAnalysisConfig(
        name=session.name,
        start_text=session.start_text,
        end_text=session.end_text,
        selected_tags=(),
    )
    return TagAnalysisConfig(
        name=session.name or previous.name or "Current study",
        start_text=session.start_text,
        end_text=session.end_text,
        selected_tags=selected_tags,
        conditions=conditions,
        preprocess_conditions=(
            session.preprocess_conditions
            or previous.preprocess_conditions
        ),
        u_value_equipment_ids=session.u_value_equipment_ids,
        formulas=session.formulas,
        markers=previous.markers,
        reference_marker_index=previous.reference_marker_index,
        sample_seconds=session.sample_seconds,
        show_rolling_average=previous.show_rolling_average,
        rolling_average_samples=previous.rolling_average_samples,
        connect_discontinuities=previous.connect_discontinuities,
        chart_visibility=previous.chart_visibility,
        series_visibility=previous.series_visibility,
        plot_styles=session.plot_styles,
    )


def session_config_from_event(
    event: TagAnalysisConfig,
    previous: SessionConfig | None = None,
) -> SessionConfig:
    preserved_tags = (
        tuple(
            identity
            for identity in previous.selected_tags
            if not _event_compatible(identity)
        )
        if previous is not None
        else ()
    )
    selected_tags: list[TagIdentity] = []
    selected_keys: set[tuple[str, str, str]] = set()
    for identity in (*event.selected_tags, *preserved_tags):
        if identity.key not in selected_keys:
            selected_tags.append(identity)
            selected_keys.add(identity.key)

    preserved_conditions = (
        tuple(
            condition
            for condition in previous.conditions
            if not _event_compatible(condition.identity)
        )
        if previous is not None
        else ()
    )
    conditions: list[Condition] = []
    condition_keys: set[tuple[tuple[str, str, str], str, float]] = set()
    for condition in (*event.conditions, *preserved_conditions):
        key = (condition.identity.key, condition.operator, condition.value)
        if key not in condition_keys:
            conditions.append(condition)
            condition_keys.add(key)

    return SessionConfig(
        name=(previous.name if previous is not None else event.name)
        or "Current study",
        source_label=(
            previous.source_label
            if previous is not None
            else SOURCES["live"].label
        ),
        start_text=event.start_text,
        end_text=event.end_text,
        selected_tags=tuple(selected_tags),
        conditions=tuple(conditions),
        imports=previous.imports if previous is not None else (),
        preprocess_conditions=event.preprocess_conditions,
        sample_seconds=event.sample_seconds,
        u_value_equipment_ids=event.u_value_equipment_ids,
        formulas=event.formulas,
        plot_styles=event.plot_styles,
    )


def prepare_event_workspace(
    directory: Path,
    session: SessionConfig,
) -> TagAnalysisConfig:
    directory.mkdir(parents=True, exist_ok=True)
    save_session_config(_explore_path(directory), session)
    try:
        previous = load_workspace_event(directory)
    except ValueError:
        previous = None
    event = event_config_from_session(session, previous)
    save_tag_analysis_config(_event_path(directory), event)
    return event


def update_workspace_from_event(
    directory: Path,
    event: TagAnalysisConfig,
) -> SessionConfig:
    directory.mkdir(parents=True, exist_ok=True)
    try:
        previous = load_workspace_session(directory)
    except ValueError:
        previous = None
    save_tag_analysis_config(_event_path(directory), event)
    session = session_config_from_event(event, previous)
    save_session_config(_explore_path(directory), session)
    return session
