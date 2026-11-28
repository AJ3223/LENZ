from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any


EQUIPMENT_SIGNIFICANT_DIGITS = 6


def trim_equipment_number(value: Any) -> Any:
    """Return finite equipment floats at the precision shown in setup forms."""

    if isinstance(value, bool) or not isinstance(value, float):
        return value
    if not math.isfinite(value):
        return value
    return float(format(value, f".{EQUIPMENT_SIGNIFICANT_DIGITS}g"))


def canonicalize_equipment_config(value: Any) -> Any:
    """Copy an equipment config with stable floats and legacy flow defaults."""

    result = _canonicalize_tree(value)
    if not isinstance(result, dict):
        return result
    for side in ("hot", "cold"):
        side_config = result.get(side)
        if not isinstance(side_config, dict):
            continue
        flow = side_config.setdefault("flow", {})
        if isinstance(flow, dict):
            flow.setdefault("unit", "lb_per_hr")
    return result


def _canonicalize_tree(value: Any) -> Any:
    """Recursively normalize finite float leaves without mutating the input."""

    if isinstance(value, Mapping):
        return {
            key: _canonicalize_tree(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_canonicalize_tree(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_canonicalize_tree(item) for item in value)
    return trim_equipment_number(value)
