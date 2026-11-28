"""Environment-backed settings used by the bundled Aspen bridge."""

from __future__ import annotations

import os


def runtime_setting_value(name: str, default: str = "") -> str:
    value = os.environ.get(str(name), "")
    return value.strip() if value.strip() else str(default)


def runtime_setting_int(name: str, default: int) -> int:
    try:
        return int(runtime_setting_value(name, str(default)))
    except (TypeError, ValueError):
        return int(default)


def runtime_setting_bool(name: str, *, default: bool = False) -> bool:
    value = runtime_setting_value(name, "1" if default else "0").casefold()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return bool(default)
