from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

from lenz.formulas import lmtd

from .flow import mass_flow_lb_per_hr


@dataclass(frozen=True)
class UValueSample:
    timestamp: datetime
    u_value: float
    raw_u_value: float
    lmtd: float
    corrected_lmtd: float
    heat_duty_btu_hr: float
    hot_duty_btu_hr: float | None
    cold_duty_btu_hr: float | None
    energy_balance_pct: float | None
    hot_cp: float | None
    cold_cp: float | None
    glycerine_percent: float | None
    hot_mass_flow_lb_hr: float | None = None
    cold_mass_flow_lb_hr: float | None = None
    hot_delta_t_f: float | None = None
    cold_delta_t_f: float | None = None
    lmtd_correction_factor: float = 1.0


@dataclass(frozen=True)
class DutyReconciliationSummary:
    sample_count: int
    hot_duty_btu_hr: float | None
    cold_duty_btu_hr: float | None
    median_mismatch_pct: float | None
    hot_mass_flow_lb_hr: float | None
    cold_mass_flow_lb_hr: float | None
    hot_delta_t_f: float | None
    cold_delta_t_f: float | None
    hot_cp: float | None
    cold_cp: float | None
    hot_side_u: float | None
    cold_side_u: float | None


@dataclass(frozen=True)
class UValueSummary:
    sample_count: int
    median_u: float | None
    median_energy_balance_pct: float | None
    before_median_u: float | None
    after_median_u: float | None
    improvement_pct: float | None
    percent_of_clean: float | None


class InvalidHistorianGlycerinePercent(ValueError):
    """A single historian composition reading is physically impossible."""

    def __init__(self, percent: float) -> None:
        self.percent = percent
        super().__init__(
            f"Historian glycerine percent {percent:g} is outside 0 to 100."
        )


def saturated_steam_temperature_f_from_psig(pressure_psig: float) -> float:
    """Approximate saturated-steam temperature for a measured gauge pressure.

    The Antoine correlation is valid across the industrial steam-pressure range
    used by LENZ. The result is a monitoring approximation, not a steam-
    table replacement for design or relief calculations.
    """

    pressure_psia = float(pressure_psig) + 14.6959
    if not math.isfinite(pressure_psia) or pressure_psia <= 0:
        raise ValueError("Saturated-steam pressure must be above absolute vacuum.")
    pressure_mmhg = pressure_psia * 51.7149325715
    temperature_c = 1810.94 / (8.14019 - math.log10(pressure_mmhg)) - 244.485
    if not 99.0 <= temperature_c <= 374.0:
        raise ValueError("Steam pressure is outside the supported saturation range.")
    return temperature_c * 9.0 / 5.0 + 32.0


def _finite(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _binding_reading(binding: Mapping[str, Any], value: object) -> float | None:
    number = _finite(value)
    if number is None:
        return None
    transform = str(binding.get("value_transform", "")).strip()
    if not transform:
        return number
    if transform == "saturated_steam_f_from_psig":
        try:
            return saturated_steam_temperature_f_from_psig(number)
        except ValueError:
            return None
    return None


def _interpolate(points: Sequence[Sequence[object]], x_value: float) -> float:
    cleaned = sorted(
        (float(item[0]), float(item[1]))
        for item in points
        if len(item) >= 2
    )
    if not cleaned:
        raise ValueError("Fluid profile has no interpolation points.")
    if x_value <= cleaned[0][0]:
        return cleaned[0][1]
    if x_value >= cleaned[-1][0]:
        return cleaned[-1][1]
    for (x1, y1), (x2, y2) in zip(cleaned, cleaned[1:]):
        if x1 <= x_value <= x2:
            if math.isclose(x1, x2):
                return (y1 + y2) / 2
            fraction = (x_value - x1) / (x2 - x1)
            return y1 + fraction * (y2 - y1)
    raise ValueError("Could not interpolate fluid profile.")


def glycerine_water_cp(
    temperature_f: float,
    glycerine_percent: float,
    profile: Mapping[str, Any],
) -> float:
    percent = float(glycerine_percent)
    if not 0 <= percent <= 100:
        raise ValueError("Glycerine percent must be between 0 and 100.")
    if str(profile.get("mixing_rule", "")) != "mass_weighted":
        raise ValueError("Unsupported glycerine mixing rule.")
    pure_cp = _interpolate(profile.get("pure_glycerine_cp", ()), temperature_f)
    water_cp = float(profile.get("water_cp", 1.0))
    fraction = percent / 100.0
    return fraction * pure_cp + (1.0 - fraction) * water_cp


def _cp_for_side(
    equipment: Mapping[str, Any],
    side: str,
    readings: Mapping[str, float],
    profiles: Mapping[str, Mapping[str, Any]],
) -> tuple[float | None, float | None]:
    side_config = equipment.get(side, {})
    cp_config = (
        side_config.get("cp", {})
        if isinstance(side_config, Mapping)
        else {}
    )
    if not isinstance(cp_config, Mapping):
        return None, None
    mode = str(cp_config.get("mode", "fixed"))
    if mode == "fixed":
        return _finite(cp_config.get("value")), None
    if mode != "glycerine_water":
        return None, None
    source = str(cp_config.get("glycerine_percent_source", "fixed"))
    if source == "tag":
        role = str(cp_config.get("glycerine_percent_tag_role", ""))
        percent = _finite(readings.get(role))
    else:
        percent = _finite(cp_config.get("glycerine_percent"))
    if percent is None:
        return None, None
    profile_id = str(
        cp_config.get("profile", "glycerine_water_demo")
    )
    profile = profiles.get(profile_id)
    if profile is None:
        return None, percent
    inlet = _finite(readings.get(f"{side}_temp_in"))
    outlet = _finite(readings.get(f"{side}_temp_out"))
    if inlet is None or outlet is None:
        return None, percent
    if source == "tag" and not 0 <= percent <= 100:
        raise InvalidHistorianGlycerinePercent(percent)
    return glycerine_water_cp((inlet + outlet) / 2, percent, profile), percent


def _side_duty(
    readings: Mapping[str, float],
    side: str,
    cp: float | None,
    mass_flow: float | None,
) -> float | None:
    inlet = _finite(readings.get(f"{side}_temp_in"))
    outlet = _finite(readings.get(f"{side}_temp_out"))
    if mass_flow is None or inlet is None or outlet is None or cp is None:
        return None
    return abs(mass_flow * cp * (inlet - outlet))


def calculate_sample(
    equipment: Mapping[str, Any],
    timestamp: datetime,
    readings: Mapping[str, float],
    profiles: Mapping[str, Mapping[str, Any]],
) -> UValueSample | None:
    area = _finite(equipment.get("area_ft2"))
    defaults = equipment.get("_defaults", {})
    if not isinstance(defaults, Mapping):
        defaults = {}
    if area is None or area <= 0:
        return None
    spec_mtd_config = equipment.get(
        "spec_mtd_correction",
        defaults.get("spec_mtd_correction", {}),
    )
    if not isinstance(spec_mtd_config, Mapping):
        spec_mtd_config = {}
    use_spec_mtd = bool(spec_mtd_config.get("enabled"))
    spec_mtd = _finite(spec_mtd_config.get("spec_mtd_f"))
    correction = _finite(equipment.get("correction_factor"))
    if correction is None:
        correction = _finite(defaults.get("correction_factor")) or 1.0
    if use_spec_mtd:
        if spec_mtd is None or spec_mtd <= 0:
            return None
    elif correction <= 0:
        return None
    temperatures = {
        role: _finite(readings.get(role))
        for role in (
            "hot_temp_in",
            "hot_temp_out",
            "cold_temp_in",
            "cold_temp_out",
        )
    }
    if any(value is None for value in temperatures.values()):
        return None
    try:
        delta_t_1 = temperatures["hot_temp_in"] - temperatures["cold_temp_out"]
        delta_t_2 = temperatures["hot_temp_out"] - temperatures["cold_temp_in"]
        lmtd_value = lmtd(delta_t_1, delta_t_2)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    if use_spec_mtd:
        correction = spec_mtd / lmtd_value
        corrected_lmtd = spec_mtd
    else:
        corrected_lmtd = lmtd_value * correction
    if corrected_lmtd <= 0:
        return None
    hot_cp, hot_percent = _cp_for_side(equipment, "hot", readings, profiles)
    cold_cp, cold_percent = _cp_for_side(equipment, "cold", readings, profiles)
    hot_mass_flow = mass_flow_lb_per_hr(
        equipment,
        "hot",
        readings.get("hot_flow"),
    )
    cold_mass_flow = mass_flow_lb_per_hr(
        equipment,
        "cold",
        readings.get("cold_flow"),
    )
    hot_duty = _side_duty(readings, "hot", hot_cp, hot_mass_flow)
    cold_duty = _side_duty(readings, "cold", cold_cp, cold_mass_flow)
    hot_delta_t = abs(
        temperatures["hot_temp_in"] - temperatures["hot_temp_out"]
    )
    cold_delta_t = abs(
        temperatures["cold_temp_in"] - temperatures["cold_temp_out"]
    )
    method = str(equipment.get("duty_method") or defaults.get("duty_method") or "auto")
    if method == "hot":
        duties = [hot_duty] if hot_duty is not None else []
    elif method == "cold":
        duties = [cold_duty] if cold_duty is not None else []
    else:
        duties = [value for value in (hot_duty, cold_duty) if value is not None]
    if not duties:
        return None
    heat_duty = statistics.fmean(duties)
    raw_u = heat_duty / (area * corrected_lmtd)
    energy_balance = None
    if hot_duty is not None and cold_duty is not None:
        average_duty = (hot_duty + cold_duty) / 2
        if average_duty > 0:
            energy_balance = abs(hot_duty - cold_duty) / average_duty * 100
    u_value = raw_u
    normalization = equipment.get("normalization", defaults.get("normalization", {}))
    if isinstance(normalization, Mapping) and bool(normalization.get("enabled")):
        exponent = _finite(normalization.get("exponent")) or 0.8
        normalized: list[float] = []
        for side, duty, current in (
            ("hot", hot_duty, hot_mass_flow),
            ("cold", cold_duty, cold_mass_flow),
        ):
            reference = _finite(normalization.get(f"reference_{side}_flow"))
            if duty is not None and reference and current and current > 0:
                normalized.append(raw_u * (reference / current) ** exponent)
        if normalized:
            u_value = statistics.fmean(normalized)
    return UValueSample(
        timestamp=timestamp,
        u_value=u_value,
        raw_u_value=raw_u,
        lmtd=lmtd_value,
        corrected_lmtd=corrected_lmtd,
        heat_duty_btu_hr=heat_duty,
        hot_duty_btu_hr=hot_duty,
        cold_duty_btu_hr=cold_duty,
        energy_balance_pct=energy_balance,
        hot_cp=hot_cp,
        cold_cp=cold_cp,
        glycerine_percent=(
            hot_percent if hot_percent is not None else cold_percent
        ),
        hot_mass_flow_lb_hr=hot_mass_flow,
        cold_mass_flow_lb_hr=cold_mass_flow,
        hot_delta_t_f=hot_delta_t,
        cold_delta_t_f=cold_delta_t,
        lmtd_correction_factor=correction,
    )


def summarize_duty_reconciliation(
    samples: Sequence[UValueSample],
    *,
    area_ft2: float | None,
) -> DutyReconciliationSummary:
    """Summarize the two independent duty calculations for a time window."""

    def median_attribute(attribute: str) -> float | None:
        values = [
            number
            for sample in samples
            if (number := _finite(getattr(sample, attribute, None))) is not None
        ]
        return statistics.median(values) if values else None

    area = _finite(area_ft2)

    def median_side_u(duty_attribute: str) -> float | None:
        if area is None or area <= 0:
            return None
        values: list[float] = []
        for sample in samples:
            duty = _finite(getattr(sample, duty_attribute, None))
            corrected_lmtd = _finite(
                getattr(sample, "corrected_lmtd", None)
            )
            if duty is None or corrected_lmtd is None or corrected_lmtd <= 0:
                continue
            values.append(duty / (area * corrected_lmtd))
        return statistics.median(values) if values else None

    return DutyReconciliationSummary(
        sample_count=len(samples),
        hot_duty_btu_hr=median_attribute("hot_duty_btu_hr"),
        cold_duty_btu_hr=median_attribute("cold_duty_btu_hr"),
        median_mismatch_pct=median_attribute("energy_balance_pct"),
        hot_mass_flow_lb_hr=median_attribute("hot_mass_flow_lb_hr"),
        cold_mass_flow_lb_hr=median_attribute("cold_mass_flow_lb_hr"),
        hot_delta_t_f=median_attribute("hot_delta_t_f"),
        cold_delta_t_f=median_attribute("cold_delta_t_f"),
        hot_cp=median_attribute("hot_cp"),
        cold_cp=median_attribute("cold_cp"),
        hot_side_u=median_side_u("hot_duty_btu_hr"),
        cold_side_u=median_side_u("cold_duty_btu_hr"),
    )


def calculate_series(
    equipment: Mapping[str, Any],
    rows: Sequence[Sequence[object]],
    profiles: Mapping[str, Mapping[str, Any]],
    *,
    diagnostics: dict[str, int] | None = None,
) -> tuple[UValueSample, ...]:
    bindings = equipment.get("tags", {})
    if not isinstance(bindings, Mapping):
        if diagnostics is not None:
            diagnostics.update(
                {
                    "candidate_timestamps": 0,
                    "rejected_glycerine_percent": 0,
                }
            )
        return ()
    roles_by_key: dict[
        tuple[str, str, str],
        list[tuple[str, Mapping[str, Any]]],
    ] = {}
    for role, binding in bindings.items():
        if not isinstance(binding, Mapping):
            continue
        key = (
            str(binding.get("server", "")).strip(),
            str(binding.get("map", "")).strip(),
            str(binding.get("tag", "")).strip(),
        )
        if all(key):
            roles_by_key.setdefault(key, []).append((str(role), binding))
    by_time: dict[datetime, dict[str, float]] = {}
    for row in rows:
        if len(row) < 8 or not isinstance(row[0], datetime):
            continue
        matches = roles_by_key.get((str(row[6]), str(row[7]), str(row[1])), ())
        for role, binding in matches:
            value = _binding_reading(binding, row[2])
            if value is not None:
                by_time.setdefault(row[0], {})[role] = value
    samples: list[UValueSample] = []
    rejected_glycerine_percent = 0
    for timestamp, readings in sorted(by_time.items()):
        try:
            sample = calculate_sample(
                equipment,
                timestamp,
                readings,
                profiles,
            )
        except InvalidHistorianGlycerinePercent:
            rejected_glycerine_percent += 1
            continue
        if sample is not None:
            samples.append(sample)
    if diagnostics is not None:
        diagnostics.update(
            {
                "candidate_timestamps": len(by_time),
                "rejected_glycerine_percent": rejected_glycerine_percent,
            }
        )
    return tuple(samples)


def summarize_samples(
    samples: Sequence[UValueSample],
    *,
    clean_date: datetime | None,
    clean_u: float | None,
) -> UValueSummary:
    values = [item.u_value for item in samples]
    balances = [
        item.energy_balance_pct
        for item in samples
        if item.energy_balance_pct is not None
    ]
    before = (
        [item.u_value for item in samples if item.timestamp < clean_date]
        if clean_date
        else []
    )
    after = (
        [item.u_value for item in samples if item.timestamp >= clean_date]
        if clean_date
        else []
    )
    before_median = statistics.median(before) if before else None
    after_median = statistics.median(after) if after else None
    improvement = None
    if before_median and after_median is not None:
        improvement = (after_median / before_median - 1) * 100
    median_u = statistics.median(values) if values else None
    percent_of_clean = (
        median_u / clean_u * 100
        if median_u is not None and clean_u is not None and clean_u > 0
        else None
    )
    return UValueSummary(
        sample_count=len(samples),
        median_u=median_u,
        median_energy_balance_pct=(
            statistics.median(balances) if balances else None
        ),
        before_median_u=before_median,
        after_median_u=after_median,
        improvement_pct=improvement,
        percent_of_clean=percent_of_clean,
    )
