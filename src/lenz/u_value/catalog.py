from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from lenz.config import PROJECT_ROOT, user_config_path
from lenz.models import TagIdentity

from .config_values import canonicalize_equipment_config
from .flow import flow_conversion_problem, flow_conversion_ready


SEED_PATH = PROJECT_ROOT / "config" / "u_value_equipment.seed.json"
FLUID_PROFILE_PATH = PROJECT_ROOT / "config" / "u_value_fluid_profiles.json"
EQUIPMENT_ROLES = (
    "hot_flow",
    "hot_temp_in",
    "hot_temp_out",
    "cold_flow",
    "cold_temp_in",
    "cold_temp_out",
)
TEMPERATURE_ROLES = (
    "hot_temp_in",
    "hot_temp_out",
    "cold_temp_in",
    "cold_temp_out",
)


def default_override_path() -> Path:
    return user_config_path("u_value_equipment.overrides.json")


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read U-value configuration {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"U-value configuration {path} must contain an object.")
    return payload


def _deep_merge(base: Any, override: Any) -> Any:
    if isinstance(base, dict) and isinstance(override, Mapping):
        merged = copy.deepcopy(base)
        for key, value in override.items():
            merged[key] = _deep_merge(merged.get(key), value)
        return merged
    return copy.deepcopy(override)


def _positive_number(value: object) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0


def _binding_ready(binding: object) -> bool:
    return (
        isinstance(binding, Mapping)
        and bool(str(binding.get("tag", "")).strip())
        and bool(str(binding.get("server", "")).strip())
        and bool(str(binding.get("map", "")).strip())
    )


def cp_ready(equipment: Mapping[str, Any], side: str) -> bool:
    side_config = equipment.get(side, {})
    cp = side_config.get("cp", {}) if isinstance(side_config, Mapping) else {}
    if not isinstance(cp, Mapping):
        return False
    mode = str(cp.get("mode", "fixed"))
    if mode == "fixed":
        return _positive_number(cp.get("value"))
    if mode != "glycerine_water":
        return False
    source = str(cp.get("glycerine_percent_source", "fixed"))
    if source == "fixed":
        try:
            percent = float(cp.get("glycerine_percent"))
        except (TypeError, ValueError):
            return False
        return math.isfinite(percent) and 0 <= percent <= 100
    role = str(cp.get("glycerine_percent_tag_role", "")).strip()
    tags = equipment.get("tags", {})
    return bool(role) and isinstance(tags, Mapping) and _binding_ready(tags.get(role))


def equipment_readiness(equipment: Mapping[str, Any]) -> tuple[str, tuple[str, ...]]:
    issues: list[str] = []
    tags = equipment.get("tags", {})
    if not isinstance(tags, Mapping):
        tags = {}
    if not _positive_number(equipment.get("area_ft2")):
        issues.append("heat-transfer area")
    spec_mtd_config = equipment.get("spec_mtd_correction", {})
    if (
        isinstance(spec_mtd_config, Mapping)
        and bool(spec_mtd_config.get("enabled"))
        and not _positive_number(spec_mtd_config.get("spec_mtd_f"))
    ):
        issues.append("spec-sheet MTD / corrected LMTD")
    for role in TEMPERATURE_ROLES:
        if not _binding_ready(tags.get(role)):
            issues.append(role.replace("_", " "))
    usable_sides = [
        side
        for side in ("hot", "cold")
        if _binding_ready(tags.get(f"{side}_flow"))
        and flow_conversion_ready(equipment, side)
        and cp_ready(equipment, side)
    ]
    if not usable_sides:
        for side in ("hot", "cold"):
            if _binding_ready(tags.get(f"{side}_flow")):
                problem = flow_conversion_problem(equipment, side)
                if problem:
                    issues.append(f"{side} {problem}")
        issues.append("one complete flow + Cp side")
    if issues:
        return "Needs setup", tuple(issues)
    if len(usable_sides) == 1:
        return f"Ready ({usable_sides[0]} side)", ()
    if not _positive_number(equipment.get("clean_u")):
        return "Ready (no clean U)", ()
    return "Ready", ()


def binding_identity(binding: Mapping[str, Any]) -> TagIdentity:
    return TagIdentity(
        tag=str(binding.get("tag", "")).strip(),
        server=str(binding.get("server", "")).strip(),
        map_name=str(binding.get("map", "")).strip(),
        description=str(binding.get("description", "")).strip(),
        units=str(binding.get("units", "")).strip(),
    )


def equipment_identities(equipment: Mapping[str, Any]) -> tuple[TagIdentity, ...]:
    tags = equipment.get("tags", {})
    if not isinstance(tags, Mapping):
        return ()
    result: list[TagIdentity] = []
    seen: set[tuple[str, str, str]] = set()
    for binding in tags.values():
        if not _binding_ready(binding):
            continue
        identity = binding_identity(binding)
        if identity.key not in seen:
            seen.add(identity.key)
            result.append(identity)
    return tuple(result)


class CatalogStore:
    def __init__(
        self,
        seed_path: Path = SEED_PATH,
        override_path: Path | None = None,
    ) -> None:
        self.seed_path = seed_path
        self.override_path = override_path or default_override_path()
        self._seed_payload: dict[str, Any] = {}
        self._override_payload: dict[str, Any] = {}
        self.defaults: dict[str, Any] = {}
        self.equipment: list[dict[str, Any]] = []
        self.hidden_equipment: list[dict[str, Any]] = []
        self.reload()

    def reload(self) -> None:
        self._seed_payload = _read_json(self.seed_path)
        self._override_payload = _read_json(self.override_path)
        self.defaults = canonicalize_equipment_config(
            _deep_merge(
                self._seed_payload.get("defaults", {}),
                self._override_payload.get("defaults", {}),
            )
        )
        seed_items = {
            str(item.get("id", "")).strip(): item
            for item in self._seed_payload.get("equipment", ())
            if isinstance(item, dict) and str(item.get("id", "")).strip()
        }
        overrides = self._override_payload.get("equipment", {})
        if not isinstance(overrides, Mapping):
            overrides = {}
        merged: list[dict[str, Any]] = []
        for equipment_id, item in seed_items.items():
            value = canonicalize_equipment_config(
                _deep_merge(item, overrides.get(equipment_id, {}))
            )
            value["id"] = equipment_id
            value["_defaults"] = copy.deepcopy(self.defaults)
            value["_has_override"] = equipment_id in overrides
            merged.append(value)
        for equipment_id, item in overrides.items():
            if equipment_id in seed_items or not isinstance(item, Mapping):
                continue
            value = canonicalize_equipment_config(_deep_merge({}, item))
            value["id"] = equipment_id
            value["_defaults"] = copy.deepcopy(self.defaults)
            value["_has_override"] = True
            merged.append(value)
        raw_hidden = self._override_payload.get("hidden_equipment", ())
        if not isinstance(raw_hidden, (list, tuple, set)):
            raw_hidden = ()
        hidden_ids = {
            str(equipment_id).strip()
            for equipment_id in raw_hidden
            if str(equipment_id).strip()
        }
        self.equipment = sorted(
            (
                item
                for item in merged
                if str(item["id"]) not in hidden_ids
            ),
            key=lambda item: str(item["id"]),
        )
        self.hidden_equipment = sorted(
            (
                item
                for item in merged
                if str(item["id"]) in hidden_ids
            ),
            key=lambda item: str(item["id"]),
        )

    def get(self, equipment_id: str) -> dict[str, Any]:
        match = next(
            (item for item in self.equipment if item["id"] == equipment_id),
            None,
        )
        if match is None:
            raise KeyError(equipment_id)
        return copy.deepcopy(match)

    def workbook_default(self, equipment_id: str) -> dict[str, Any] | None:
        match = next(
            (
                item
                for item in self._seed_payload.get("equipment", ())
                if isinstance(item, Mapping)
                and str(item.get("id", "")).strip() == equipment_id
            ),
            None,
        )
        if match is None:
            return None
        value = canonicalize_equipment_config(match)
        value["id"] = equipment_id
        value["_defaults"] = copy.deepcopy(self.defaults)
        value["_has_override"] = False
        return value

    def save_override(self, equipment: Mapping[str, Any]) -> Path:
        return self.save_overrides((equipment,))

    def save_overrides(self, equipment_items: Sequence[Mapping[str, Any]]) -> Path:
        """Save a validated group of equipment changes in one atomic write."""

        prepared: list[tuple[str, dict[str, Any]]] = []
        seen: set[str] = set()
        for equipment in equipment_items:
            equipment_id = str(equipment.get("id", "")).strip().upper()
            if not equipment_id:
                raise ValueError("Equipment ID is required for every imported sheet.")
            if equipment_id in seen:
                raise ValueError(
                    f"Equipment ID {equipment_id} appears more than once in this import."
                )
            seen.add(equipment_id)
            cleaned = canonicalize_equipment_config(
                {
                    key: copy.deepcopy(value)
                    for key, value in equipment.items()
                    if not str(key).startswith("_") and key != "id"
                }
            )
            prepared.append((equipment_id, cleaned))
        if not prepared:
            raise ValueError("There are no valid exchanger sheets to import.")

        payload = copy.deepcopy(self._override_payload)
        payload["version"] = 1
        equipment_payload = payload.setdefault("equipment", {})
        if not isinstance(equipment_payload, dict):
            equipment_payload = {}
            payload["equipment"] = equipment_payload
        for equipment_id, cleaned in prepared:
            equipment_payload[equipment_id] = cleaned
        hidden = payload.get("hidden_equipment", [])
        if isinstance(hidden, list):
            payload["hidden_equipment"] = [
                item
                for item in hidden
                if str(item).strip().upper() not in seen
            ]
        self._write_override(payload)
        self.reload()
        return self.override_path

    def hide_equipment(self, equipment_id: str) -> bool:
        equipment_id = str(equipment_id).strip()
        if not any(
            item["id"] == equipment_id
            for item in (*self.equipment, *self.hidden_equipment)
        ):
            return False
        payload = copy.deepcopy(self._override_payload)
        hidden = payload.setdefault("hidden_equipment", [])
        if not isinstance(hidden, list):
            hidden = []
            payload["hidden_equipment"] = hidden
        if equipment_id not in hidden:
            hidden.append(equipment_id)
        payload["version"] = 1
        self._write_override(payload)
        self.reload()
        return True

    def restore_equipment(self, equipment_id: str) -> bool:
        equipment_id = str(equipment_id).strip()
        payload = copy.deepcopy(self._override_payload)
        hidden = payload.get("hidden_equipment", [])
        if not isinstance(hidden, list) or equipment_id not in hidden:
            return False
        payload["hidden_equipment"] = [
            item
            for item in hidden
            if str(item).strip() != equipment_id
        ]
        self._write_override(payload)
        self.reload()
        return True

    def remove_override(self, equipment_id: str) -> bool:
        payload = copy.deepcopy(self._override_payload)
        equipment_payload = payload.get("equipment", {})
        if not isinstance(equipment_payload, dict) or equipment_id not in equipment_payload:
            return False
        del equipment_payload[equipment_id]
        self._write_override(payload)
        self.reload()
        return True

    def _write_override(self, payload: Mapping[str, Any]) -> None:
        self.override_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.override_path.with_name(f".{self.override_path.name}.tmp")
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temporary.replace(self.override_path)
        self._override_payload = dict(payload)


def load_fluid_profiles(path: Path = FLUID_PROFILE_PATH) -> dict[str, dict[str, Any]]:
    payload = _read_json(path)
    profiles: dict[str, dict[str, Any]] = {}
    for item in payload.get("profiles", ()):
        if not isinstance(item, dict):
            continue
        profile_id = str(item.get("id", "")).strip()
        if profile_id:
            profiles[profile_id] = copy.deepcopy(item)
    return profiles
