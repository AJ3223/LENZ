from __future__ import annotations

import math
from typing import Any, Mapping


FLOW_UNIT_LB_PER_HR = "lb_per_hr"
FLOW_UNIT_GPM = "gpm"


def _finite(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def normalize_flow_unit(value: object) -> str:
    normalized = str(value or "").strip().casefold().replace("_", " ")
    normalized = " ".join(normalized.replace("-", " ").split())
    aliases = {
        "": FLOW_UNIT_LB_PER_HR,
        "lb/hr": FLOW_UNIT_LB_PER_HR,
        "lb per hr": FLOW_UNIT_LB_PER_HR,
        "lbs/hr": FLOW_UNIT_LB_PER_HR,
        "lbs per hr": FLOW_UNIT_LB_PER_HR,
        "lbm/hr": FLOW_UNIT_LB_PER_HR,
        "mass": FLOW_UNIT_LB_PER_HR,
        "mass flow": FLOW_UNIT_LB_PER_HR,
        "gpm": FLOW_UNIT_GPM,
        "gal/min": FLOW_UNIT_GPM,
        "gallon/min": FLOW_UNIT_GPM,
        "gallons/min": FLOW_UNIT_GPM,
        "gallons per minute": FLOW_UNIT_GPM,
    }
    return aliases.get(normalized, "")


def side_flow_configuration(
    equipment: Mapping[str, Any],
    side: str,
) -> dict[str, Any]:
    defaults = equipment.get("_defaults", {})
    if not isinstance(defaults, Mapping):
        defaults = {}
    default_flow = defaults.get("flow", {})
    if not isinstance(default_flow, Mapping):
        default_flow = {}
    side_config = equipment.get(side, {})
    if not isinstance(side_config, Mapping):
        side_config = {}
    flow_config = side_config.get("flow", {})
    if not isinstance(flow_config, Mapping):
        flow_config = {}

    unit_value = flow_config.get(
        "unit",
        default_flow.get("unit", FLOW_UNIT_LB_PER_HR),
    )
    unit = normalize_flow_unit(unit_value)
    scale = _finite(flow_config.get("scale_to_lb_per_hr"))
    if scale is None:
        scale = _finite(equipment.get("flow_scale_to_lb_per_hr"))
    if scale is None:
        scale = _finite(defaults.get("flow_scale_to_lb_per_hr"))
    if scale is None:
        scale = _finite(default_flow.get("scale_to_lb_per_hr"))
    density = _finite(flow_config.get("density_lb_per_gal"))
    if density is None:
        density = _finite(default_flow.get("density_lb_per_gal"))
    return {
        "unit": unit,
        "scale_to_lb_per_hr": scale if scale is not None else 1.0,
        "density_lb_per_gal": density,
    }


def flow_conversion_problem(
    equipment: Mapping[str, Any],
    side: str,
) -> str:
    config = side_flow_configuration(equipment, side)
    unit = config["unit"]
    if not unit:
        return "flow unit must be lb/hr or GPM"
    if unit == FLOW_UNIT_GPM:
        density = config["density_lb_per_gal"]
        if density is None or density <= 0:
            return "GPM flow requires density in lb/gal"
        return ""
    scale = config["scale_to_lb_per_hr"]
    if scale is None or scale <= 0:
        return "mass-flow multiplier must be greater than zero"
    return ""


def flow_conversion_ready(
    equipment: Mapping[str, Any],
    side: str,
) -> bool:
    return not flow_conversion_problem(equipment, side)


def mass_flow_lb_per_hr(
    equipment: Mapping[str, Any],
    side: str,
    raw_flow: object,
) -> float | None:
    flow = _finite(raw_flow)
    if flow is None:
        return None
    config = side_flow_configuration(equipment, side)
    if config["unit"] == FLOW_UNIT_GPM:
        density = config["density_lb_per_gal"]
        if density is None or density <= 0:
            return None
        return abs(flow * density * 60.0)
    if config["unit"] == FLOW_UNIT_LB_PER_HR:
        scale = config["scale_to_lb_per_hr"]
        if scale is None or scale <= 0:
            return None
        return abs(flow * scale)
    return None
