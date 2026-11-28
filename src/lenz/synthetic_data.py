from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

import duckdb

from .config import DEFAULT_SYNTHETIC_DB_PATH, PROJECT_ROOT, SourceSpec, user_config_path


DEFAULT_OUTPUT_PATH = DEFAULT_SYNTHETIC_DB_PATH
DEFAULT_STUDY_PATH = user_config_path("studies", "demo-hx-404-wash.json")
DEFAULT_DAYS = 14
DEFAULT_SEED = 741
SYNTHETIC_SCHEMA_VERSION = 1
SYNTHETIC_SERVER = "LENZ-DEMO"
SYNTHETIC_AREA = "SYNTHETIC TRAIN"
_ONE_DAY_MINUTES = 24 * 60
_CLEANING_INTERVAL_MINUTES = 3 * _ONE_DAY_MINUTES
_DEMO_WASH_START_MINUTE = 36 * 60
_DEMO_WASH_PERIOD_MINUTES = 48 * 60
_DEMO_WASH_DURATION_MINUTES = 30
_DEMO_FOULING_MINUTES = 72 * 60
_DEMO_SCHEDULE_CYCLE_MINUTES = 14 * _ONE_DAY_MINUTES
_DEMO_WASH_STARTS = tuple(
    hours * 60 for hours in (36, 84, 144, 186, 240, 270, 318)
)

DEMO_TAGS = {
    "inlet_temperature": "DEMO-HX-404-TI-IN",
    "outlet_temperature": "DEMO-HX-404-TI-OUT",
    "process_flow": "DEMO-HX-404-FI-PROCESS",
    "wash_signal": "DEMO-HX-404-XV-WASH",
    "demand_signal": "DEMO-HX-404-TI-UTILITY",
    "production_signal": "DEMO-HX-404-FI-PRODUCTION",
    "run_signal": "DEMO-HX-404-XS-RUN",
    "utility_pressure": "DEMO-HX-404-PI-UTILITY",
    "controller_output": "DEMO-HX-404-TIC-OUT",
    "utility_path_signal": "DEMO-HX-404-XV-UTILITY",
}


@dataclass(frozen=True)
class TagProfile:
    server: str
    map_name: str
    tag: str
    area: str
    description: str
    units: str
    kind: str
    base: float
    amplitude: float = 0.0
    noise: float = 0.0
    phase: float = 0.0
    delta: float = 0.0
    minimum: float = -1.0e12
    maximum: float = 1.0e12
    decimals: int = 3
    dropout: bool = True
    cleaning_interval_minutes: int = _CLEANING_INTERVAL_MINUTES
    cleaning_offset_minutes: int = 0
    degradation: float = 0.25

    @property
    def key(self) -> tuple[str, str, str]:
        return self.server, self.map_name, self.tag

    @property
    def normalized_key(self) -> tuple[str, str, str]:
        return tuple(value.casefold() for value in self.key)


@dataclass(frozen=True)
class SyntheticDatasetSummary:
    path: Path
    start: datetime
    end: datetime
    seed: int
    tag_count: int
    row_count: int
    event_count: int


def _positive(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _stable_fraction(*values: object) -> float:
    digest = hashlib.sha256(
        "|".join(str(value) for value in values).encode("utf-8")
    ).digest()
    return int.from_bytes(digest[:8], "big") / float(2**64 - 1)


def _side_flow_details(
    equipment: Mapping[str, Any],
    side: str,
    *,
    equipment_index: int,
) -> tuple[float, float, str]:
    side_config = equipment.get(side, {})
    if not isinstance(side_config, Mapping):
        side_config = {}
    flow_config = side_config.get("flow", {})
    if not isinstance(flow_config, Mapping):
        flow_config = {}
    defaults = equipment.get("_defaults", {})
    if not isinstance(defaults, Mapping):
        defaults = {}
    default_flow = defaults.get("flow", {})
    if not isinstance(default_flow, Mapping):
        default_flow = {}
    unit = str(flow_config.get("unit") or default_flow.get("unit") or "lb_per_hr")
    reference = _positive(
        equipment.get("normalization", {}).get(f"reference_{side}_flow")
        if isinstance(equipment.get("normalization"), Mapping)
        else None
    )
    cp_config = side_config.get("cp", {})
    cp = (
        _positive(cp_config.get("value"))
        if isinstance(cp_config, Mapping)
        else None
    )
    cp_value = cp or 0.60
    if unit.strip().casefold() in {"gpm", "gal/min", "gallons_per_minute"}:
        base = reference if reference is not None and reference < 2_000 else None
        if base is None:
            base = 420.0 + 380.0 * _stable_fraction(equipment_index, side, "gpm")
        density = _positive(flow_config.get("density_lb_per_gal")) or 8.34
        return base, base * density * 60.0 * cp_value, "gpm"
    base = reference or (
        16_000.0
        + 34_000.0 * _stable_fraction(equipment_index, side, "mass-flow")
    )
    return base, base * cp_value, "lb/hr"


def _profile_for_equipment_role(
    equipment: Mapping[str, Any],
    role: str,
    binding: Mapping[str, Any],
    *,
    equipment_index: int,
    hot_flow: float,
    cold_flow: float,
    hot_delta: float,
    cold_delta: float,
    hot_inlet: float,
    cold_inlet: float,
    hot_units: str,
    cold_units: str,
) -> TagProfile:
    equipment_id = str(equipment.get("id", f"HX-{equipment_index + 1}"))
    phase = equipment_index * 0.47
    common = {
        "server": str(binding.get("server", "")),
        "map_name": str(binding.get("map", "")),
        "tag": str(binding.get("tag", "")),
        "area": f"SYNTHETIC — {equipment_id}",
        "description": (
            f"SYNTHETIC: {str(binding.get('description') or role.replace('_', ' '))}"
        ),
        "phase": phase,
        "cleaning_offset_minutes": (
            0 if equipment_index == 0 else (equipment_index * 317) % 3_600
        ),
    }
    if binding.get("value_transform") == "saturated_steam_f_from_psig":
        return TagProfile(
            **common,
            units="psig",
            kind="pressure",
            base=42.0,
            amplitude=3.5,
            noise=0.15,
            minimum=5.0,
            maximum=120.0,
        )
    if role == "hot_flow":
        return TagProfile(
            **common,
            units=hot_units,
            kind="flow",
            base=hot_flow,
            amplitude=0.02 * hot_flow,
            noise=0.004 * hot_flow,
            minimum=0.0,
        )
    if role == "cold_flow":
        return TagProfile(
            **common,
            units=cold_units,
            kind="flow",
            base=cold_flow,
            amplitude=0.02 * cold_flow,
            noise=0.004 * cold_flow,
            minimum=0.0,
        )
    if role == "hot_temp_in":
        return TagProfile(
            **common,
            units="deg F",
            kind="hot_temp_in",
            base=hot_inlet,
            amplitude=2.2,
            noise=0.22,
        )
    if role == "hot_temp_out":
        return TagProfile(
            **common,
            units="deg F",
            kind="hot_temp_out",
            base=hot_inlet,
            delta=hot_delta,
            amplitude=2.2,
            noise=0.22,
        )
    if role == "cold_temp_in":
        return TagProfile(
            **common,
            units="deg F",
            kind="cold_temp_in",
            base=cold_inlet,
            amplitude=1.6,
            noise=0.18,
        )
    if role == "cold_temp_out":
        return TagProfile(
            **common,
            units="deg F",
            kind="cold_temp_out",
            base=cold_inlet,
            delta=cold_delta,
            amplitude=1.6,
            noise=0.18,
        )
    return TagProfile(
        **common,
        units="%",
        kind="percent",
        base=78.0,
        amplitude=1.5,
        noise=0.2,
        minimum=0.0,
        maximum=100.0,
    )


def _equipment_profiles(payload: Mapping[str, Any]) -> list[TagProfile]:
    defaults = payload.get("defaults", {})
    if not isinstance(defaults, Mapping):
        defaults = {}
    profiles: list[TagProfile] = []
    for equipment_index, raw_equipment in enumerate(payload.get("equipment", ())):
        if not isinstance(raw_equipment, Mapping):
            continue
        equipment = dict(raw_equipment)
        equipment["_defaults"] = defaults
        area = _positive(equipment.get("area_ft2")) or 350.0
        hot_flow, hot_capacity, hot_units = _side_flow_details(
            equipment, "hot", equipment_index=equipment_index
        )
        cold_flow, cold_capacity, cold_units = _side_flow_details(
            equipment, "cold", equipment_index=equipment_index
        )
        clean_u = _positive(equipment.get("clean_u"))
        dirty_u = _positive(equipment.get("dirty_u"))
        target_u = clean_u or (dirty_u * 1.18 if dirty_u else 55.0)
        spec_mtd = equipment.get("spec_mtd_correction", {})
        corrected_lmtd = (
            _positive(spec_mtd.get("spec_mtd_f"))
            if isinstance(spec_mtd, Mapping) and bool(spec_mtd.get("enabled"))
            else None
        ) or 38.0
        target_duty = target_u * area * corrected_lmtd
        hot_inlet = 198.0 + 28.0 * _stable_fraction(equipment_index, "hot-in")
        cold_inlet = 72.0 + 25.0 * _stable_fraction(equipment_index, "cold-in")
        maximum_duty = min(hot_capacity, cold_capacity) * (
            hot_inlet - cold_inlet
        ) * 0.72
        target_duty = min(target_duty, maximum_duty)
        hot_delta = max(8.0, target_duty / hot_capacity)
        cold_delta = max(8.0, target_duty / cold_capacity)
        tags = equipment.get("tags", {})
        if not isinstance(tags, Mapping):
            continue
        for role, binding in tags.items():
            if not isinstance(binding, Mapping) or not str(binding.get("tag", "")).strip():
                continue
            profiles.append(
                _profile_for_equipment_role(
                    equipment,
                    str(role),
                    binding,
                    equipment_index=equipment_index,
                    hot_flow=hot_flow,
                    cold_flow=cold_flow,
                    hot_delta=hot_delta,
                    cold_delta=cold_delta,
                    hot_inlet=hot_inlet,
                    cold_inlet=cold_inlet,
                    hot_units=hot_units,
                    cold_units=cold_units,
                )
            )
    return profiles


def demo_event_study_profiles() -> tuple[TagProfile, ...]:
    common = {
        "server": SYNTHETIC_SERVER,
        "area": SYNTHETIC_AREA,
        "cleaning_interval_minutes": _DEMO_WASH_PERIOD_MINUTES,
        "cleaning_offset_minutes": 0,
        "degradation": 0.45,
        "dropout": False,
    }
    analog = "UNIQ_ANALOGPVMAP"
    discrete = "IP_DISCRETEMAP"
    return (
        TagProfile(
            **common,
            map_name=analog,
            tag=DEMO_TAGS["inlet_temperature"],
            description="SYNTHETIC: process inlet temperature",
            units="deg F",
            kind="event_inlet",
            base=188.0,
            amplitude=2.8,
            noise=0.12,
            phase=0.7,
        ),
        TagProfile(
            **common,
            map_name=analog,
            tag=DEMO_TAGS["outlet_temperature"],
            description="SYNTHETIC: process outlet temperature with fouling recovery",
            units="deg F",
            kind="event_outlet",
            base=188.0,
            amplitude=2.8,
            noise=0.12,
            phase=0.7,
        ),
        TagProfile(
            **common,
            map_name=analog,
            tag=DEMO_TAGS["process_flow"],
            description="SYNTHETIC: process mass flow",
            units="lb/hr",
            kind="event_flow",
            base=36_000.0,
            amplitude=700.0,
            noise=110.0,
            phase=0.7,
            minimum=0.0,
        ),
        TagProfile(
            **common,
            map_name=discrete,
            tag=DEMO_TAGS["wash_signal"],
            description="SYNTHETIC: wash valve open state",
            units="state",
            kind="event_wash",
            base=0.0,
            decimals=0,
        ),
        TagProfile(
            **common,
            map_name=analog,
            tag=DEMO_TAGS["demand_signal"],
            description="SYNTHETIC: cooling utility supply temperature",
            units="deg F",
            kind="event_demand",
            base=82.0,
            amplitude=3.5,
            noise=0.12,
            phase=0.2,
        ),
        TagProfile(
            **common,
            map_name=analog,
            tag=DEMO_TAGS["production_signal"],
            description="SYNTHETIC: production flow",
            units="lb/hr",
            kind="event_production",
            base=31_500.0,
            amplitude=850.0,
            noise=120.0,
            phase=0.8,
            minimum=0.0,
        ),
        TagProfile(
            **common,
            map_name=discrete,
            tag=DEMO_TAGS["run_signal"],
            description="SYNTHETIC: process running state",
            units="state",
            kind="event_run",
            base=1.0,
            decimals=0,
        ),
        TagProfile(
            **common,
            map_name=analog,
            tag=DEMO_TAGS["utility_pressure"],
            description="SYNTHETIC: cooling utility pressure",
            units="psig",
            kind="event_pressure",
            base=43.0,
            amplitude=2.0,
            noise=0.12,
            phase=0.4,
            minimum=0.0,
        ),
        TagProfile(
            **common,
            map_name="UNIQ_ANAIVPMAP",
            tag=DEMO_TAGS["controller_output"],
            description="SYNTHETIC: cooling valve controller output",
            units="%",
            kind="event_controller",
            base=42.0,
            amplitude=4.0,
            noise=0.35,
            phase=0.6,
            minimum=0.0,
            maximum=100.0,
        ),
        TagProfile(
            **common,
            map_name=discrete,
            tag=DEMO_TAGS["utility_path_signal"],
            description="SYNTHETIC: cooling utility path open state",
            units="state",
            kind="event_utility_path",
            base=1.0,
            decimals=0,
        ),
    )


def _merge_profile(
    profiles: dict[tuple[str, str, str], TagProfile], profile: TagProfile
) -> None:
    existing = profiles.get(profile.normalized_key)
    if existing is None:
        profiles[profile.normalized_key] = profile
        return
    description = existing.description or profile.description
    units = existing.units or profile.units
    profiles[profile.normalized_key] = replace(
        existing,
        description=description,
        units=units,
    )


def build_tag_profiles(
    project_root: Path = PROJECT_ROOT,
    *,
    include_demo: bool = True,
) -> tuple[TagProfile, ...]:
    """Generate tag models from the bundled fictional equipment and wash scenario."""
    root = Path(project_root)
    equipment_path = root / "config" / "u_value_equipment.seed.json"
    payload = json.loads(equipment_path.read_text(encoding="utf-8"))
    profiles: dict[tuple[str, str, str], TagProfile] = {}
    for profile in _equipment_profiles(payload):
        _merge_profile(profiles, profile)
    if include_demo:
        for profile in demo_event_study_profiles():
            _merge_profile(profiles, profile)
    return tuple(
        sorted(
            profiles.values(),
            key=lambda item: (item.tag.casefold(), item.server.casefold(), item.map_name.casefold()),
        )
    )


def _plant_running(minute_index: int) -> bool:
    weekly_minute = minute_index % (7 * _ONE_DAY_MINUTES)
    return not (6 * _ONE_DAY_MINUTES + 120 <= weekly_minute < 6 * _ONE_DAY_MINUTES + 360)


def _demo_wash_active(minute_index: int) -> bool:
    cycle_start = (
        minute_index // _DEMO_SCHEDULE_CYCLE_MINUTES
    ) * _DEMO_SCHEDULE_CYCLE_MINUTES
    return any(
        cycle_start + wash_start <= minute_index
        < cycle_start + wash_start + _DEMO_WASH_DURATION_MINUTES
        for wash_start in _DEMO_WASH_STARTS
    )


def _demo_age_since_wash(minute_index: int) -> int:
    cycle = minute_index // _DEMO_SCHEDULE_CYCLE_MINUTES
    candidates = [
        cycle_index * _DEMO_SCHEDULE_CYCLE_MINUTES
        + wash_start
        + _DEMO_WASH_DURATION_MINUTES
        for cycle_index in (cycle - 1, cycle)
        if cycle_index >= 0
        for wash_start in _DEMO_WASH_STARTS
    ]
    completed = [wash_end for wash_end in candidates if wash_end <= minute_index]
    return minute_index - max(completed) if completed else max(0, minute_index)


def _demo_wash_starts(minute_count: int) -> tuple[int, ...]:
    return tuple(
        cycle_start + wash_start
        for cycle_start in range(
            0,
            minute_count,
            _DEMO_SCHEDULE_CYCLE_MINUTES,
        )
        for wash_start in _DEMO_WASH_STARTS
        if cycle_start + wash_start < minute_count
    )


def synthetic_value(
    profile: TagProfile,
    *,
    minute_index: int,
    timestamp: datetime,
    seed: int,
) -> float:
    """Return one deterministic signal value for unit tests and diagnostics."""
    del timestamp  # The minute index intentionally anchors repeatable process behavior.
    daily_angle = math.tau * minute_index / _ONE_DAY_MINUTES
    rate = (
        1.0
        + 0.07 * math.sin(daily_angle + profile.phase)
        + 0.035 * math.sin(math.tau * minute_index / 480.0 + profile.phase / 2.0)
    )
    wave = profile.amplitude * (
        0.65 * math.sin(daily_angle + profile.phase)
        + 0.35 * math.sin(
            math.tau * minute_index / 360.0 + profile.phase / 2.0
        )
    )
    noise = profile.noise * math.sin(
        (minute_index + 1) * (12.9898 + profile.phase * 0.017)
        + seed * 0.123
    )
    cleaning_interval = max(1, profile.cleaning_interval_minutes)
    cleaning_age = (
        minute_index + profile.cleaning_offset_minutes
    ) % cleaning_interval
    performance = 1.0 - profile.degradation * cleaning_age / cleaning_interval
    running = _plant_running(minute_index)
    ambient = 72.0 + 7.0 * math.sin(daily_angle - 0.9)
    rate_delta = max(rate, 0.1) ** -0.2
    wash_active = _demo_wash_active(minute_index)
    event_running = running and not wash_active
    event_age = _demo_age_since_wash(minute_index)
    event_performance = 22.0 - 10.0 * min(
        event_age / _DEMO_FOULING_MINUTES, 1.0
    )

    if profile.kind == "flow":
        value = profile.base * rate + wave + noise if running else 0.0
    elif profile.kind == "hot_temp_in":
        value = profile.base + wave + noise if running else ambient + 5.0 + noise
    elif profile.kind == "hot_temp_out":
        value = (
            profile.base + wave - profile.delta * performance * rate_delta + noise
            if running
            else ambient + 3.0 + noise
        )
    elif profile.kind == "cold_temp_in":
        value = profile.base + wave + noise if running else ambient + 1.0 + noise
    elif profile.kind == "cold_temp_out":
        value = (
            profile.base + wave + profile.delta * performance * rate_delta + noise
            if running
            else ambient + 2.0 + noise
        )
    elif profile.kind == "temperature":
        value = profile.base + wave + 5.0 * (1.0 - performance) + noise
    elif profile.kind == "setpoint":
        value = profile.base + profile.amplitude * (
            1.0 if (minute_index // 480) % 2 else -1.0
        ) + noise
    elif profile.kind == "controller":
        value = profile.base + wave + 55.0 * (1.0 - performance) + noise
    elif profile.kind in {"pressure", "density", "ph", "percent", "generic"}:
        value = profile.base + wave + noise
    elif profile.kind == "event_inlet":
        value = profile.base + wave + noise
    elif profile.kind == "event_outlet":
        value = profile.base + wave - event_performance + noise
    elif profile.kind == "event_flow":
        value = profile.base * rate + wave + noise if event_running else 0.0
    elif profile.kind == "event_wash":
        value = 1.0 if wash_active else 0.0
    elif profile.kind == "event_demand":
        value = profile.base + wave + noise
    elif profile.kind == "event_production":
        value = profile.base * rate + wave + noise if event_running else 0.0
    elif profile.kind == "event_run":
        value = 1.0 if event_running else 0.0
    elif profile.kind == "event_pressure":
        value = profile.base + wave - 4.0 * (1.0 - performance) + noise
    elif profile.kind == "event_controller":
        value = profile.base + wave + 42.0 * min(
            event_age / _DEMO_WASH_START_MINUTE, 1.0
        ) + noise
    elif profile.kind == "event_utility_path":
        value = 1.0 if event_running else 0.0
    else:
        raise ValueError(f"Unsupported synthetic signal kind: {profile.kind}")
    value = min(max(value, profile.minimum), profile.maximum)
    return round(value, profile.decimals)


def _profile_rows(profiles: Sequence[TagProfile]) -> list[tuple[object, ...]]:
    return [
        (
            profile.server,
            profile.map_name,
            profile.tag,
            profile.area,
            profile.description,
            profile.units,
            profile.kind,
            profile.base,
            profile.amplitude,
            profile.noise,
            profile.phase,
            profile.delta,
            profile.minimum,
            profile.maximum,
            profile.decimals,
            profile.dropout,
            profile.cleaning_interval_minutes,
            profile.cleaning_offset_minutes,
            profile.degradation,
        )
        for profile in profiles
    ]


def _create_schema(
    connection: duckdb.DuckDBPyConnection,
    *,
    start: datetime,
    end: datetime,
    seed: int,
    profiles: Sequence[TagProfile],
) -> None:
    minute_count = int((end - start).total_seconds() // 60) + 1
    connection.execute("SET threads TO 4")
    connection.execute("SET preserve_insertion_order = false")
    connection.execute(
        """
        CREATE TABLE synthetic_tag_profiles (
            server VARCHAR,
            map VARCHAR,
            tag VARCHAR,
            area VARCHAR,
            description VARCHAR,
            units VARCHAR,
            kind VARCHAR,
            base DOUBLE,
            amplitude DOUBLE,
            noise DOUBLE,
            phase DOUBLE,
            delta DOUBLE,
            minimum DOUBLE,
            maximum DOUBLE,
            decimals INTEGER,
            dropout BOOLEAN,
            cleaning_interval_minutes BIGINT,
            cleaning_offset_minutes BIGINT,
            degradation DOUBLE
        )
        """
    )
    connection.executemany(
        "INSERT INTO synthetic_tag_profiles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        _profile_rows(profiles),
    )
    connection.execute(
        """
        CREATE TABLE synthetic_wash_schedule (
            wash_start_minute BIGINT,
            wash_end_minute BIGINT
        )
        """
    )
    wash_starts = _demo_wash_starts(minute_count)
    if wash_starts:
        connection.executemany(
            "INSERT INTO synthetic_wash_schedule VALUES (?, ?)",
            [
                (minute, minute + _DEMO_WASH_DURATION_MINUTES)
                for minute in wash_starts
            ],
        )
    connection.execute(
        """
        CREATE TABLE ip21_history_rollup_1min AS
        WITH timeline AS (
            SELECT
                i::BIGINT AS minute_index,
                CAST(? AS TIMESTAMP) + i * INTERVAL '1 minute' AS time_stamp,
                2 * pi() * i / 1440.0 AS daily_angle,
                NOT (
                    i % 10080 >= 8760
                    AND i % 10080 < 9000
                ) AS plant_running,
                EXISTS (
                    SELECT 1
                    FROM synthetic_wash_schedule schedule
                    WHERE i >= schedule.wash_start_minute
                      AND i < schedule.wash_end_minute
                ) AS wash_active,
                i - coalesce(
                    (
                        SELECT max(schedule.wash_end_minute)
                        FROM synthetic_wash_schedule schedule
                        WHERE schedule.wash_end_minute <= i
                    ),
                    0
                ) AS event_age
            FROM range(?) AS minutes(i)
        ),
        expanded AS (
            SELECT
                t.*,
                p.*,
                1.0
                    + 0.07 * sin(t.daily_angle + p.phase)
                    + 0.035 * sin(2 * pi() * t.minute_index / 480.0 + p.phase / 2.0)
                    AS rate,
                p.amplitude * (
                    0.65 * sin(t.daily_angle + p.phase)
                    + 0.35 * sin(
                        2 * pi() * t.minute_index / 360.0 + p.phase / 2.0
                    )
                ) AS wave,
                p.noise * sin(
                    (t.minute_index + 1) * (12.9898 + p.phase * 0.017)
                    + ? * 0.123
                ) AS signal_noise,
                1.0 - p.degradation * (
                    (t.minute_index + p.cleaning_offset_minutes)
                    % greatest(p.cleaning_interval_minutes, 1)
                ) / greatest(p.cleaning_interval_minutes, 1) AS performance,
                72.0 + 7.0 * sin(t.daily_angle - 0.9) AS ambient,
                22.0 - 10.0 * least(t.event_age / 4320.0, 1.0)
                    AS event_performance
            FROM timeline t
            CROSS JOIN synthetic_tag_profiles p
        ),
        modeled AS (
            SELECT
                *,
                CASE kind
                    WHEN 'flow' THEN CASE
                        WHEN plant_running THEN base * rate + wave + signal_noise
                        ELSE 0.0 END
                    WHEN 'hot_temp_in' THEN CASE
                        WHEN plant_running THEN base + wave + signal_noise
                        ELSE ambient + 5.0 + signal_noise END
                    WHEN 'hot_temp_out' THEN CASE
                        WHEN plant_running THEN
                            base + wave - delta * performance * pow(greatest(rate, 0.1), -0.2) + signal_noise
                        ELSE ambient + 3.0 + signal_noise END
                    WHEN 'cold_temp_in' THEN CASE
                        WHEN plant_running THEN base + wave + signal_noise
                        ELSE ambient + 1.0 + signal_noise END
                    WHEN 'cold_temp_out' THEN CASE
                        WHEN plant_running THEN
                            base + wave + delta * performance * pow(greatest(rate, 0.1), -0.2) + signal_noise
                        ELSE ambient + 2.0 + signal_noise END
                    WHEN 'temperature' THEN
                        base + wave + 5.0 * (1.0 - performance) + signal_noise
                    WHEN 'setpoint' THEN
                        base + amplitude * CASE WHEN (minute_index // 480) % 2 = 1 THEN 1 ELSE -1 END + signal_noise
                    WHEN 'controller' THEN
                        base + wave + 55.0 * (1.0 - performance) + signal_noise
                    WHEN 'pressure' THEN base + wave + signal_noise
                    WHEN 'density' THEN base + wave + signal_noise
                    WHEN 'ph' THEN base + wave + signal_noise
                    WHEN 'percent' THEN base + wave + signal_noise
                    WHEN 'generic' THEN base + wave + signal_noise
                    WHEN 'event_inlet' THEN base + wave + signal_noise
                    WHEN 'event_outlet' THEN
                        base + wave - event_performance + signal_noise
                    WHEN 'event_flow' THEN CASE
                        WHEN plant_running AND NOT wash_active THEN base * rate + wave + signal_noise
                        ELSE 0.0 END
                    WHEN 'event_wash' THEN CASE WHEN wash_active THEN 1.0 ELSE 0.0 END
                    WHEN 'event_demand' THEN base + wave + signal_noise
                    WHEN 'event_production' THEN CASE
                        WHEN plant_running AND NOT wash_active THEN base * rate + wave + signal_noise
                        ELSE 0.0 END
                    WHEN 'event_run' THEN CASE
                        WHEN plant_running AND NOT wash_active THEN 1.0 ELSE 0.0 END
                    WHEN 'event_pressure' THEN
                        base + wave - 4.0 * (1.0 - performance) + signal_noise
                    WHEN 'event_controller' THEN
                        base + wave + 42.0 * least(event_age / 4320.0, 1.0) + signal_noise
                    WHEN 'event_utility_path' THEN CASE
                        WHEN plant_running AND NOT wash_active THEN 1.0 ELSE 0.0 END
                    ELSE NULL
                END AS raw_value
            FROM expanded
        )
        SELECT
            time_stamp,
            area,
            tag,
            server,
            map,
            round(greatest(minimum, least(maximum, raw_value)), decimals) AS value,
            description,
            units
        FROM modeled
        WHERE raw_value IS NOT NULL
          AND NOT (
              dropout
              AND minute_index > 0
              AND (
                  (minute_index + CAST(round(phase * 100) AS BIGINT)) % 4320
                  BETWEEN 840 AND 849
                  OR (minute_index + CAST(round(phase * 1000) AS BIGINT)) % 997 = 0
              )
          )
        """,
        [start, minute_count, seed],
    )
    connection.execute(
        """
        CREATE TABLE ip21_history_rollup_5min AS
        SELECT
            time_bucket(INTERVAL '5 minutes', time_stamp) AS time_stamp,
            arg_max(area, time_stamp) AS area,
            tag,
            server,
            map,
            CASE
                WHEN upper(map) LIKE '%DISC%'
                    THEN arg_max(value, time_stamp)
                ELSE avg(value)
            END AS value,
            arg_max(description, time_stamp) AS description,
            arg_max(units, time_stamp) AS units
        FROM ip21_history_rollup_1min
        GROUP BY 1, tag, server, map
        """
    )
    connection.execute(
        "CREATE VIEW ip21_history AS SELECT * FROM ip21_history_rollup_1min"
    )
    connection.execute(
        """
        CREATE TABLE tag_manifest AS
        SELECT server, map, tag, area, description, units
        FROM synthetic_tag_profiles
        ORDER BY tag, server, map
        """
    )
    connection.execute(
        """
        CREATE TABLE synthetic_dataset_info (
            key VARCHAR PRIMARY KEY,
            value VARCHAR
        )
        """
    )
    info = (
        ("format", "lenz-synthetic-historian"),
        ("schema_version", str(SYNTHETIC_SCHEMA_VERSION)),
        ("generated_at", datetime.now().replace(microsecond=0).isoformat()),
        ("start", start.isoformat(sep=" ")),
        ("end", end.isoformat(sep=" ")),
        ("seed", str(seed)),
        ("tag_count", str(len(profiles))),
        (
            "warning",
            "SYNTHETIC DATA — not observed plant history and not for operating decisions",
        ),
    )
    connection.executemany("INSERT INTO synthetic_dataset_info VALUES (?, ?)", info)
    connection.execute(
        """
        CREATE TABLE synthetic_events (
            time_stamp TIMESTAMP,
            event_type VARCHAR,
            asset_id VARCHAR,
            description VARCHAR
        )
        """
    )
    events: list[tuple[object, ...]] = []
    for minute in range(_CLEANING_INTERVAL_MINUTES, minute_count, _CLEANING_INTERVAL_MINUTES):
        events.append(
            (
                start + timedelta(minutes=minute),
                "cleaning",
                "CONFIGURED HX TRAIN",
                "Synthetic exchanger cleaning; modeled U recovers abruptly",
            )
        )
    for minute in wash_starts:
        events.append(
            (
                start + timedelta(minutes=minute),
                "wash",
                "DEMO-HX-404",
                "Synthetic 30-minute wash with measurable performance recovery",
            )
        )
    for minute in range(
        6 * _ONE_DAY_MINUTES + 120,
        minute_count,
        7 * _ONE_DAY_MINUTES,
    ):
        events.append(
            (
                start + timedelta(minutes=minute),
                "planned downtime",
                "SYNTHETIC TRAIN",
                "Synthetic four-hour planned outage",
            )
        )
    if events:
        connection.executemany("INSERT INTO synthetic_events VALUES (?, ?, ?, ?)", events)
    connection.execute("ANALYZE")


def generate_synthetic_snapshot(
    output_path: Path,
    *,
    start: datetime,
    end: datetime,
    seed: int = DEFAULT_SEED,
    profiles: Sequence[TagProfile] | None = None,
    force: bool = False,
) -> SyntheticDatasetSummary:
    """Atomically generate a LENZ-compatible, read-only test snapshot."""
    output = Path(output_path).expanduser().absolute()
    if start.utcoffset() is not None or end.utcoffset() is not None:
        raise ValueError("Synthetic snapshot times must be plant-local and timezone-naive.")
    if end < start:
        raise ValueError("Synthetic snapshot end must be on or after its start.")
    if start.second or start.microsecond or end.second or end.microsecond:
        raise ValueError("Synthetic snapshot times must be aligned to whole minutes.")
    selected_profiles = tuple(
        build_tag_profiles(PROJECT_ROOT) if profiles is None else profiles
    )
    if not selected_profiles:
        raise ValueError("At least one synthetic tag profile is required.")
    normalized_keys = [profile.normalized_key for profile in selected_profiles]
    if len(normalized_keys) != len(set(normalized_keys)):
        raise ValueError("Synthetic tag profiles must have unique identities.")
    if output.exists() and not force:
        raise FileExistsError(
            f"Synthetic historian already exists: {output}. Use force=True to replace it."
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.stem}.building-{os.getpid()}{output.suffix}")
    if temporary.exists():
        temporary.unlink()
    connection: duckdb.DuckDBPyConnection | None = None
    try:
        connection = duckdb.connect(str(temporary))
        _create_schema(
            connection,
            start=start,
            end=end,
            seed=int(seed),
            profiles=selected_profiles,
        )
        row_count = int(
            connection.execute(
                "SELECT count(*) FROM ip21_history_rollup_1min"
            ).fetchone()[0]
        )
        event_count = int(
            connection.execute("SELECT count(*) FROM synthetic_events").fetchone()[0]
        )
        connection.close()
        connection = None
        os.replace(temporary, output)
    except Exception:
        if connection is not None:
            connection.close()
        temporary.unlink(missing_ok=True)
        raise
    return SyntheticDatasetSummary(
        path=output,
        start=start,
        end=end,
        seed=int(seed),
        tag_count=len(selected_profiles),
        row_count=row_count,
        event_count=event_count,
    )


def write_demo_study_config(path: Path = DEFAULT_STUDY_PATH) -> Path:
    from .event_study.models import AnalysisSettings, StudyMetadata
    from .event_study.study_config import save_study
    from .models import TagIdentity

    profiles = {profile.tag: profile for profile in demo_event_study_profiles()}

    def identity(role: str) -> TagIdentity:
        profile = profiles[DEMO_TAGS[role]]
        return TagIdentity(
            tag=profile.tag,
            server=profile.server,
            map_name=profile.map_name,
            area=profile.area,
            description=profile.description,
            units=profile.units,
        )

    roles: dict[str, TagIdentity | None] = {role: identity(role) for role in DEMO_TAGS}
    destination = Path(path)
    save_study(
        destination,
        source_key="active",
        metadata=StudyMetadata(
            asset_id="DEMO-HX-404",
            study_name="Synthetic cooling performance and wash recovery",
            process_purpose="Exercise event detection, recovery, thresholds, and reports.",
            consequence_of_degradation="Synthetic outlet cooling weakens as fouling accumulates.",
            operating_note="All values are generated and must not be used for operating decisions.",
            analyst_note="Seven 30-minute washes recur across the 14-day demo.",
        ),
        settings=AnalysisSettings(
            service="cooling",
            minimum_process_flow=20_000.0,
            full_wash_minutes=20.0,
            candidate_minimum=10.0,
            candidate_maximum=22.0,
            candidate_step=1.0,
            meaningful_recovery=3.0,
            warning_target_hours=12.0,
            persistence_minutes=60.0,
            minimum_cycle_minutes=60.0,
            minimum_comparable_minutes=60.0,
            minimum_candidate_washes=2,
        ),
        roles=roles,
    )
    return destination


def write_demo_trend_session(end: datetime) -> Path:
    from .models import TagIdentity
    from .session_config import SessionConfig, save_session_config

    tags = tuple(
        TagIdentity(
            tag=profile.tag,
            server=profile.server,
            map_name=profile.map_name,
            area=profile.area,
            description=profile.description,
            units=profile.units,
        )
        for profile in build_tag_profiles()
        if profile.tag in {"DEMO-HX-101-TI-HOT-IN", "DEMO-HX-101-TI-HOT-OUT"}
    )
    session = SessionConfig(
        name="DEMO-HX-101 temperature trends",
        source_label="LENZ demo historian (synthetic)",
        start_text=(end - timedelta(hours=12)).isoformat(sep=" "),
        end_text=end.isoformat(sep=" "),
        selected_tags=tags,
        conditions=(),
        imports=(),
    )
    return save_session_config(
        user_config_path("saved_sessions", "demo-hx-101-temperatures.json"), session
    )


def ensure_default_demo(source: SourceSpec) -> None:
    if source.path != DEFAULT_OUTPUT_PATH:
        return
    if not DEFAULT_OUTPUT_PATH.exists():
        end = datetime.now().replace(second=0, microsecond=0)
        try:
            generate_synthetic_snapshot(
                DEFAULT_OUTPUT_PATH,
                start=end - timedelta(days=DEFAULT_DAYS) + timedelta(minutes=1),
                end=end,
            )
        except FileExistsError:
            # Another launcher prepared the snapshot while this one was starting.
            pass
    trend_path = user_config_path("saved_sessions", "demo-hx-101-temperatures.json")
    if not trend_path.exists():
        with duckdb.connect(str(DEFAULT_OUTPUT_PATH), read_only=True) as connection:
            coverage = connection.execute("SELECT max(time_stamp) FROM ip21_history").fetchone()
        if coverage is None or coverage[0] is None:
            raise ValueError("The demo snapshot is empty. Regenerate it with lenz.synthetic_data --force.")
        write_demo_trend_session(coverage[0])
    if not DEFAULT_STUDY_PATH.exists():
        write_demo_study_config()


def _parse_end(value: str | None) -> datetime:
    if not value:
        return datetime.now().replace(second=0, microsecond=0)
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is not None:
        raise ValueError("Use a plant-local --end value without a timezone offset.")
    return parsed.replace(second=0, microsecond=0)


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Generate realistic, deterministic synthetic historian data for LENZ."
        )
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_PATH)
    parser.add_argument("--study-output", type=Path, default=DEFAULT_STUDY_PATH)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument(
        "--end",
        help="Plant-local end time in ISO format; defaults to the current minute.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Replace an existing synthetic snapshot.",
    )
    parser.add_argument(
        "--no-study-config",
        action="store_true",
        help="Do not create the reusable DEMO-HX-404 event-study configuration.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _argument_parser()
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be at least 1")
    end = _parse_end(args.end)
    start = end - timedelta(days=args.days) + timedelta(minutes=1)
    try:
        summary = generate_synthetic_snapshot(
            args.output,
            start=start,
            end=end,
            seed=args.seed,
            force=args.force,
        )
        study_path = None
        if not args.no_study_config:
            study_path = write_demo_study_config(args.study_output)
        if summary.path == DEFAULT_OUTPUT_PATH:
            write_demo_trend_session(summary.end)
    except (OSError, ValueError, duckdb.Error) as exc:
        parser.exit(1, f"Synthetic data generation failed: {exc}\n")
    print("Synthetic LENZ historian created")
    print(f"  Database: {summary.path}")
    print(f"  Coverage: {summary.start:%Y-%m-%d %H:%M} to {summary.end:%Y-%m-%d %H:%M}")
    print(f"  Tags: {summary.tag_count:,}")
    print(f"  One-minute rows: {summary.row_count:,}")
    print(f"  Seed: {summary.seed}")
    if study_path is not None:
        print(f"  Event-study preset: {study_path}")
    print("  WARNING: synthetic data only; never use it for operating decisions.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
