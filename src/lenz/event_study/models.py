from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from lenz.models import TagIdentity


@dataclass(frozen=True)
class AnalysisSettings:
    service: str
    minimum_process_flow: float
    full_wash_minutes: float
    candidate_minimum: float
    candidate_maximum: float
    candidate_step: float
    meaningful_recovery: float
    warning_target_hours: float
    persistence_minutes: float
    minimum_cycle_minutes: float = 30.0
    minimum_comparable_minutes: float = 30.0
    minimum_candidate_washes: int = 5
    demand_operator: str = ">="
    demand_value: float | None = None
    production_operator: str = ">="
    production_value: float | None = None
    wash_active_when: str = "high"
    run_active_when: str = "high"
    utility_path_active_when: str = "high"


@dataclass(frozen=True)
class StudyMetadata:
    asset_id: str
    study_name: str
    process_purpose: str = ""
    consequence_of_degradation: str = ""
    operating_note: str = ""
    analyst_note: str = ""


@dataclass(frozen=True)
class AnalysisRequest:
    start: datetime
    end: datetime
    inlet_temperature: TagIdentity
    outlet_temperature: TagIdentity
    process_flow: TagIdentity
    wash_signal: TagIdentity
    demand_signal: TagIdentity | None
    production_signal: TagIdentity | None
    run_signal: TagIdentity | None
    utility_pressure: TagIdentity | None
    controller_output: TagIdentity | None
    utility_path_signal: TagIdentity | None
    settings: AnalysisSettings
    metadata: StudyMetadata
    output_directory: Path
