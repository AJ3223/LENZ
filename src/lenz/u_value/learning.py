from __future__ import annotations

import copy
import hashlib
import json
import math
import statistics
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from lenz.config import user_config_path
from lenz.models import Condition, TagIdentity

from .calculation import UValueSample


LEARNING_FORMAT = "lenz-u-value-learning"
LEARNING_VERSION = 1
DATE_PRECISION_EXACT_TIME = "exact_time"
DATE_PRECISION_DATE_ONLY = "date_only"

ELIGIBILITY_VALID = "valid_candidate"
ELIGIBILITY_PROVISIONAL = "provisional"
ELIGIBILITY_INSUFFICIENT = "insufficient_data"
ELIGIBILITY_NO_IMPROVEMENT = "no_measurable_improvement"


def event_date_precision(event: Mapping[str, Any]) -> str:
    """Return stored precision while treating legacy events as exact-time."""

    return (
        DATE_PRECISION_DATE_ONLY
        if event.get("date_precision") == DATE_PRECISION_DATE_ONLY
        else DATE_PRECISION_EXACT_TIME
    )


def recommendation_eligibility(
    clean_u: object,
    dirty_u: object,
    event_count: object,
) -> dict[str, Any]:
    """Describe whether calculated U references are safe to use locally."""

    try:
        clean = float(clean_u)
        dirty = float(dirty_u)
    except (TypeError, ValueError):
        clean = math.nan
        dirty = math.nan
    try:
        count = max(0, int(event_count))
    except (TypeError, ValueError):
        count = 0

    if (
        count == 0
        or not math.isfinite(clean)
        or not math.isfinite(dirty)
        or clean <= 0
        or dirty <= 0
    ):
        return {
            "eligibility": ELIGIBILITY_INSUFFICIENT,
            "eligibility_label": "Insufficient data",
            "eligible": False,
            "eligibility_reason": (
                "Insufficient data: at least one included cleaning event needs "
                "valid positive Dirty and Clean U evidence."
            ),
        }
    if clean <= dirty:
        return {
            "eligibility": ELIGIBILITY_NO_IMPROVEMENT,
            "eligibility_label": "No measurable improvement",
            "eligible": False,
            "eligibility_reason": (
                "No measurable improvement: Clean U is less than or equal to "
                "Dirty U."
            ),
        }
    if count == 1:
        return {
            "eligibility": ELIGIBILITY_PROVISIONAL,
            "eligibility_label": "Provisional — one event",
            "eligible": False,
            "eligibility_reason": (
                "Provisional: only one cleaning event has usable evidence. "
                "Add a second event before using these references."
            ),
        }
    return {
        "eligibility": ELIGIBILITY_VALID,
        "eligibility_label": "Valid candidate",
        "eligible": True,
        "eligibility_reason": (
            f"Valid candidate supported by {count} cleaning events with usable "
            "Dirty and Clean U evidence."
        ),
    }


def candidate_eligibility(candidate: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(candidate, Mapping):
        return recommendation_eligibility(None, None, 0)
    return recommendation_eligibility(
        candidate.get("clean_u"),
        candidate.get("dirty_u"),
        candidate.get("event_count", 0),
    )


def default_learning_path() -> Path:
    return user_config_path("u_value_learning.json")


def condition_payload(condition: Condition) -> dict[str, Any]:
    return {
        "tag": condition.identity.tag,
        "server": condition.identity.server,
        "map": condition.identity.map_name,
        "operator": condition.operator,
        "value": float(condition.value),
    }


def canonical_conditions(
    conditions: Sequence[Condition],
) -> tuple[dict[str, Any], ...]:
    rows = [condition_payload(condition) for condition in conditions]
    rows.sort(
        key=lambda row: (
            str(row["server"]).casefold(),
            str(row["map"]).casefold(),
            str(row["tag"]).casefold(),
            str(row["operator"]),
            float(row["value"]),
        )
    )
    return tuple(rows)


def condition_signature(conditions: Sequence[Condition]) -> str:
    encoded = json.dumps(
        canonical_conditions(conditions),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def conditions_from_payload(rows: object) -> tuple[Condition, ...]:
    if not isinstance(rows, list):
        return ()
    result: list[Condition] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        try:
            value = float(row.get("value"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        tag = str(row.get("tag") or "").strip()
        server = str(row.get("server") or "").strip()
        map_name = str(row.get("map") or "").strip()
        operator = str(row.get("operator") or "").strip()
        if not all((tag, server, map_name, operator)):
            continue
        result.append(
            Condition(
                TagIdentity(tag=tag, server=server, map_name=map_name),
                operator,
                value,
            )
        )
    return tuple(result)


def profile_name(conditions: Sequence[Condition]) -> str:
    if not conditions:
        return "No run conditions"
    text = " AND ".join(item.display for item in conditions)
    return text if len(text) <= 90 else text[:87] + "..."


def evidence_statistics(samples: Sequence[UValueSample]) -> dict[str, Any]:
    values = sorted(
        float(sample.u_value)
        for sample in samples
        if math.isfinite(float(sample.u_value))
    )
    mismatches = sorted(
        float(sample.energy_balance_pct)
        for sample in samples
        if sample.energy_balance_pct is not None
        and math.isfinite(float(sample.energy_balance_pct))
    )
    if not values:
        return {
            "count": 0,
            "median": None,
            "average": None,
            "minimum": None,
            "maximum": None,
            "mad": None,
            "median_duty_mismatch_pct": (
                statistics.median(mismatches) if mismatches else None
            ),
        }
    median = statistics.median(values)
    return {
        "count": len(values),
        "median": median,
        "average": statistics.fmean(values),
        "minimum": values[0],
        "maximum": values[-1],
        "mad": statistics.median(abs(value - median) for value in values),
        "median_duty_mismatch_pct": (
            statistics.median(mismatches) if mismatches else None
        ),
    }


def evidence_fingerprint(
    equipment: Mapping[str, Any],
    conditions: Sequence[Condition],
    ranges: Mapping[str, str],
    *,
    sample_seconds: int,
) -> str:
    equipment_input = {
        key: value
        for key, value in equipment.items()
        if not str(key).startswith("_")
    }
    payload = {
        "equipment": equipment_input,
        "conditions": canonical_conditions(conditions),
        "ranges": dict(ranges),
        "sample_seconds": int(sample_seconds),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


class LearningStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_learning_path()
        self.payload: dict[str, Any] = {}
        self.reload()

    def reload(self) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            payload = {}
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Could not read U-value learning data: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("U-value learning data must contain a JSON object.")
        if payload and (
            payload.get("format") != LEARNING_FORMAT
            or payload.get("version") != LEARNING_VERSION
        ):
            raise ValueError("Unsupported U-value learning data version.")
        self.payload = payload or {
            "format": LEARNING_FORMAT,
            "version": LEARNING_VERSION,
            "equipment": {},
        }

    def _equipment(self, equipment_id: str) -> dict[str, Any]:
        equipment = self.payload.setdefault("equipment", {})
        if not isinstance(equipment, dict):
            equipment = {}
            self.payload["equipment"] = equipment
        return equipment.setdefault(
            equipment_id,
            {"cleaning_events": {}, "profiles": {}},
        )

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(
            f".{self.path.name}.{uuid.uuid4().hex}.tmp"
        )
        temporary.write_text(
            json.dumps(self.payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        for attempt in range(4):
            try:
                temporary.replace(self.path)
                break
            except PermissionError:
                if attempt == 3:
                    temporary.unlink(missing_ok=True)
                    raise
                time.sleep(0.03 * (attempt + 1))
        return self.path

    def events(
        self,
        equipment_id: str,
        *,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        rows = self._equipment(equipment_id).get("cleaning_events", {})
        if not isinstance(rows, Mapping):
            return []
        events = [
            copy.deepcopy(row)
            for row in rows.values()
            if isinstance(row, Mapping)
            and (include_archived or not bool(row.get("archived")))
        ]
        return sorted(events, key=lambda row: str(row.get("occurred_at", "")))

    def save_event(
        self,
        equipment_id: str,
        *,
        occurred_at: str,
        cleaning_type: str = "",
        notes: str = "",
        date_precision: str | None = None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        timestamp = datetime.fromisoformat(occurred_at)
        if timestamp.utcoffset() is not None:
            raise ValueError("Cleaning timestamps must use plant-local time.")
        now = datetime.now().isoformat(timespec="seconds")
        event_id = event_id or uuid.uuid4().hex
        equipment = self._equipment(equipment_id)
        events = equipment.setdefault("cleaning_events", {})
        existing = events.get(event_id, {}) if isinstance(events, dict) else {}
        precision = (
            date_precision
            if date_precision is not None
            else event_date_precision(existing)
        )
        if precision not in (DATE_PRECISION_EXACT_TIME, DATE_PRECISION_DATE_ONLY):
            raise ValueError("Cleaning date precision must be exact_time or date_only.")
        if precision == DATE_PRECISION_DATE_ONLY:
            timestamp = datetime.combine(timestamp.date(), datetime.min.time())
        row = {
            "event_id": event_id,
            "occurred_at": timestamp.isoformat(sep=" ", timespec="seconds"),
            "date_precision": precision,
            "cleaning_type": cleaning_type.strip(),
            "notes": notes.strip(),
            "archived": bool(existing.get("archived", False)),
            "created_at": existing.get("created_at", now),
            "updated_at": now,
        }
        events[event_id] = row
        self.save()
        return copy.deepcopy(row)

    def archive_event(self, equipment_id: str, event_id: str) -> None:
        equipment = self._equipment(equipment_id)
        event = equipment.get("cleaning_events", {}).get(event_id)
        if not isinstance(event, dict):
            raise KeyError(event_id)
        event["archived"] = True
        event["updated_at"] = datetime.now().isoformat(timespec="seconds")
        affected_profiles: list[str] = []
        for profile_id, profile in equipment.get("profiles", {}).items():
            if not isinstance(profile, dict):
                continue
            evidence = profile.get("event_evidence", {}).get(event_id)
            if isinstance(evidence, dict):
                evidence["included"] = False
                affected_profiles.append(str(profile_id))
        self.save()
        for profile_id in affected_profiles:
            self.recalculate(
                equipment_id,
                profile_id,
                trigger=f"archive:{event_id}",
            )

    def get_or_create_profile(
        self,
        equipment_id: str,
        conditions: Sequence[Condition],
    ) -> dict[str, Any]:
        signature = condition_signature(conditions)
        profiles = self._equipment(equipment_id).setdefault("profiles", {})
        profile = profiles.get(signature)
        if not isinstance(profile, dict):
            profile = {
                "profile_id": signature,
                "name": profile_name(conditions),
                "conditions": list(canonical_conditions(conditions)),
                "event_evidence": {},
                "recommendation_history": [],
                "current_recommendation": None,
                "applied": None,
                "applied_history": [],
                "created_at": datetime.now().isoformat(timespec="seconds"),
            }
            profiles[signature] = profile
            self.save()
        return copy.deepcopy(profile)

    def profile(
        self,
        equipment_id: str,
        conditions: Sequence[Condition],
    ) -> dict[str, Any] | None:
        profiles = self._equipment(equipment_id).get("profiles", {})
        row = profiles.get(condition_signature(conditions))
        return copy.deepcopy(row) if isinstance(row, Mapping) else None

    def rename_profile(
        self,
        equipment_id: str,
        profile_id: str,
        name: str,
    ) -> None:
        cleaned = name.strip()
        if not cleaned:
            raise ValueError("Profile name is required.")
        profile = self._equipment(equipment_id).get("profiles", {}).get(profile_id)
        if not isinstance(profile, dict):
            raise KeyError(profile_id)
        profile["name"] = cleaned
        self.save()

    def save_evidence(
        self,
        equipment_id: str,
        profile_id: str,
        event_id: str,
        evidence: Mapping[str, Any],
    ) -> None:
        profiles = self._equipment(equipment_id).setdefault("profiles", {})
        profile = profiles.get(profile_id)
        if not isinstance(profile, dict):
            raise KeyError(profile_id)
        rows = profile.setdefault("event_evidence", {})
        rows[event_id] = copy.deepcopy(dict(evidence))
        self.save()

    def set_event_included(
        self,
        equipment_id: str,
        profile_id: str,
        event_id: str,
        included: bool,
    ) -> None:
        profiles = self._equipment(equipment_id).setdefault("profiles", {})
        profile = profiles.get(profile_id)
        if not isinstance(profile, dict):
            raise KeyError(profile_id)
        evidence = profile.setdefault("event_evidence", {}).setdefault(event_id, {})
        evidence["included"] = bool(included)
        self.save()

    def recalculate(
        self,
        equipment_id: str,
        profile_id: str,
        *,
        trigger: str,
    ) -> dict[str, Any]:
        profile = self._equipment(equipment_id).get("profiles", {}).get(profile_id)
        if not isinstance(profile, dict):
            raise KeyError(profile_id)
        clean_values: list[float] = []
        dirty_values: list[float] = []
        included_event_ids: list[str] = []
        for event_id, evidence in profile.get("event_evidence", {}).items():
            if not isinstance(evidence, Mapping) or not bool(
                evidence.get("included", True)
            ):
                continue
            clean = evidence.get("clean_stats", {})
            dirty = evidence.get("dirty_stats", {})
            clean_median = clean.get("median") if isinstance(clean, Mapping) else None
            dirty_median = dirty.get("median") if isinstance(dirty, Mapping) else None
            if not isinstance(clean_median, (int, float)) or not isinstance(
                dirty_median, (int, float)
            ):
                continue
            clean_values.append(float(clean_median))
            dirty_values.append(float(dirty_median))
            included_event_ids.append(str(event_id))
        clean_u = (
            float(statistics.median(clean_values)) if clean_values else None
        )
        dirty_u = (
            float(statistics.median(dirty_values)) if dirty_values else None
        )
        history = profile.setdefault("recommendation_history", [])
        previous = (
            history[-1]
            if history and isinstance(history[-1], Mapping)
            else None
        )
        previous_clean = previous.get("clean_u") if previous else None
        previous_dirty = previous.get("dirty_u") if previous else None
        eligibility = recommendation_eligibility(
            clean_u,
            dirty_u,
            len(included_event_ids),
        )
        row = {
            "revision_id": uuid.uuid4().hex,
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "trigger": trigger,
            "clean_u": clean_u,
            "dirty_u": dirty_u,
            "previous_clean_u": previous_clean,
            "previous_dirty_u": previous_dirty,
            "clean_change": (
                clean_u - float(previous_clean)
                if clean_u is not None and previous_clean is not None
                else None
            ),
            "dirty_change": (
                dirty_u - float(previous_dirty)
                if dirty_u is not None and previous_dirty is not None
                else None
            ),
            "included_event_ids": included_event_ids,
            "event_count": len(included_event_ids),
            "method": "median_of_event_medians",
            **eligibility,
        }
        history.append(row)
        profile["current_recommendation"] = copy.deepcopy(row)
        self.save()
        return copy.deepcopy(row)

    def current_recommendation(
        self,
        equipment_id: str,
        conditions: Sequence[Condition],
    ) -> dict[str, Any] | None:
        profile = self.profile(equipment_id, conditions)
        current = profile.get("current_recommendation") if profile else None
        return copy.deepcopy(current) if isinstance(current, Mapping) else None

    @staticmethod
    def _implementation_rows(
        profile: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """Return applied references only, including one legacy current value."""
        stored_history = profile.get("applied_history", [])
        if not isinstance(stored_history, Sequence) or isinstance(
            stored_history, (str, bytes)
        ):
            stored_history = ()
        rows = [
            copy.deepcopy(dict(row))
            for row in stored_history
            if isinstance(row, Mapping)
            and row.get("clean_u") is not None
            and row.get("dirty_u") is not None
            and row.get("applied_at")
        ]
        applied = profile.get("applied")
        if isinstance(applied, Mapping):
            applied_at = str(applied.get("applied_at") or "")
            revision_id = str(applied.get("revision_id") or "")
            already_present = any(
                (
                    applied_at
                    and str(row.get("applied_at") or "") == applied_at
                )
                or (
                    revision_id
                    and str(row.get("revision_id") or "") == revision_id
                )
                for row in rows
            )
            if not already_present:
                try:
                    rows.append(
                        {
                            "revision_id": revision_id,
                            "clean_u": float(applied["clean_u"]),
                            "dirty_u": float(applied["dirty_u"]),
                            "applied_at": applied_at,
                        }
                    )
                except (KeyError, TypeError, ValueError):
                    pass
        rows.sort(key=lambda row: str(row.get("applied_at") or ""))
        return rows

    def implementation_history(
        self,
        equipment_id: str,
        conditions: Sequence[Condition],
    ) -> tuple[dict[str, Any], ...]:
        """Return only Clean/Dirty U pairs that LENZ actually used."""
        profile = self.profile(equipment_id, conditions)
        if not isinstance(profile, Mapping):
            return ()
        return tuple(self._implementation_rows(profile))

    def apply_current(
        self,
        equipment_id: str,
        conditions: Sequence[Condition],
    ) -> dict[str, Any]:
        profile_id = condition_signature(conditions)
        profile = self._equipment(equipment_id).get("profiles", {}).get(profile_id)
        if not isinstance(profile, dict):
            raise ValueError("No learning profile exists for these conditions.")
        candidate = profile.get("current_recommendation")
        if not isinstance(candidate, Mapping):
            raise ValueError("No Clean/Dirty recommendation is available.")
        eligibility = candidate_eligibility(candidate)
        if not bool(eligibility["eligible"]):
            raise ValueError(str(eligibility["eligibility_reason"]))
        clean_u = float(candidate["clean_u"])
        dirty_u = float(candidate["dirty_u"])
        if (
            not math.isfinite(clean_u)
            or not math.isfinite(dirty_u)
            or clean_u <= 0
            or dirty_u <= 0
            or clean_u <= dirty_u
        ):
            raise ValueError(
                "Apply requires positive values with Clean U greater than Dirty U."
            )
        applied = {
            "revision_id": candidate["revision_id"],
            "clean_u": clean_u,
            "dirty_u": dirty_u,
            "applied_at": datetime.now().isoformat(timespec="seconds"),
        }
        implementation_rows = self._implementation_rows(profile)
        current_applied = profile.get("applied")
        if (
            isinstance(current_applied, Mapping)
            and str(current_applied.get("revision_id") or "")
            == str(applied["revision_id"])
        ):
            profile["applied_history"] = implementation_rows
            self.save()
            return copy.deepcopy(dict(current_applied))
        implementation_rows.append(copy.deepcopy(applied))
        profile["applied_history"] = implementation_rows
        profile["applied"] = applied
        self.save()
        return copy.deepcopy(applied)

    def applied_setpoints(
        self,
        equipment_id: str,
        conditions: Sequence[Condition],
    ) -> tuple[float, float] | None:
        profile = self.profile(equipment_id, conditions)
        applied = profile.get("applied") if profile else None
        if not isinstance(applied, Mapping):
            return None
        try:
            clean_u = float(applied["clean_u"])
            dirty_u = float(applied["dirty_u"])
        except (KeyError, TypeError, ValueError):
            return None
        return clean_u, dirty_u
