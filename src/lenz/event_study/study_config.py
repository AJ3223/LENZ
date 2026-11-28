from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from lenz.config import user_config_path
from lenz.models import TagIdentity

from .models import AnalysisSettings, StudyMetadata


STUDY_CONFIG_DIR = user_config_path("studies")

ROLE_NAMES = (
    "inlet_temperature",
    "outlet_temperature",
    "process_flow",
    "wash_signal",
    "demand_signal",
    "production_signal",
    "run_signal",
    "utility_pressure",
    "controller_output",
    "utility_path_signal",
)


def available_studies() -> list[Path]:
    if not STUDY_CONFIG_DIR.exists():
        return []
    return sorted(STUDY_CONFIG_DIR.glob("*.json"))


def load_study(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    required = {"source_key", "metadata", "settings", "roles"}
    missing = required - payload.keys()
    if missing:
        raise ValueError(
            f"{path.name} is missing required section(s): {', '.join(sorted(missing))}"
        )
    # Use the app’s active source when loading a saved study.
    payload["source_key"] = "live"
    return payload


def identity_from_dict(payload: dict[str, Any]) -> TagIdentity:
    return TagIdentity(
        tag=str(payload["tag"]),
        server=str(payload["server"]),
        map_name=str(payload["map"]),
        area=str(payload.get("area", "")),
        description=str(payload.get("description", "")),
        units=str(payload.get("units", "")),
    )


def identity_to_dict(identity: TagIdentity | None) -> dict[str, str] | None:
    if identity is None:
        return None
    return {
        "tag": identity.tag,
        "server": identity.server,
        "map": identity.map_name,
        "area": identity.area,
        "description": identity.description,
        "units": identity.units,
    }


def settings_from_dict(payload: dict[str, Any]) -> AnalysisSettings:
    return AnalysisSettings(**payload)


def metadata_from_dict(payload: dict[str, Any]) -> StudyMetadata:
    return StudyMetadata(**payload)


def save_study(
    path: Path,
    *,
    source_key: str,
    metadata: StudyMetadata,
    settings: AnalysisSettings,
    roles: dict[str, TagIdentity | None],
) -> None:
    payload = {
        "format_version": 1,
        "source_key": source_key,
        "metadata": asdict(metadata),
        "settings": asdict(settings),
        "roles": {role: identity_to_dict(roles.get(role)) for role in ROLE_NAMES},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
