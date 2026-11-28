from __future__ import annotations

import getpass
import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from .catalog import default_override_path
from .config_values import trim_equipment_number


AUDIT_FORMAT = "lenz-u-value-equipment-audit"
AUDIT_VERSION = 1


def default_equipment_audit_path() -> Path:
    return default_override_path().with_name("u_value_equipment.audit.jsonl")


def _audit_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _audit_value(item)
            for key, item in value.items()
            if not str(key).startswith("_")
        }
    if isinstance(value, (list, tuple)):
        return [_audit_value(item) for item in value]
    if isinstance(value, float):
        return trim_equipment_number(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def configuration_changes(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> tuple[dict[str, Any], ...]:
    changes: list[dict[str, Any]] = []

    def compare(old: Any, new: Any, path: tuple[str, ...]) -> None:
        if isinstance(old, Mapping) or isinstance(new, Mapping):
            old_mapping = old if isinstance(old, Mapping) else {}
            new_mapping = new if isinstance(new, Mapping) else {}
            keys = sorted(
                {
                    str(key)
                    for key in (*old_mapping.keys(), *new_mapping.keys())
                    if not str(key).startswith("_")
                }
            )
            for key in keys:
                compare(
                    old_mapping.get(key),
                    new_mapping.get(key),
                    (*path, key),
                )
            return
        old_value = _audit_value(old)
        new_value = _audit_value(new)
        if old_value != new_value:
            changes.append(
                {
                    "field": ".".join(path),
                    "before": old_value,
                    "after": new_value,
                }
            )

    compare(before, after, ())
    return tuple(changes)


class EquipmentAuditLog:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_equipment_audit_path()
        self._lock = threading.Lock()

    def append(
        self,
        equipment_id: str,
        action: str,
        changes: Sequence[Mapping[str, Any]] = (),
        *,
        details: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        record = {
            "format": AUDIT_FORMAT,
            "version": AUDIT_VERSION,
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "user": getpass.getuser(),
            "workstation": os.environ.get("COMPUTERNAME", "").strip(),
            "equipment_id": str(equipment_id).strip(),
            "action": str(action).strip(),
            "changes": [_audit_value(change) for change in changes],
            "details": _audit_value(details or {}),
        }
        serialized = json.dumps(
            record,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(serialized)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
        return record

    def records(self) -> tuple[dict[str, Any], ...]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return ()
        except OSError as exc:
            raise ValueError(f"Could not read equipment change log: {exc}") from exc
        records: list[dict[str, Any]] = []
        for line_number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Equipment change log line {line_number} is invalid: {exc}"
                ) from exc
            if not isinstance(record, dict):
                raise ValueError(
                    f"Equipment change log line {line_number} is not an object."
                )
            records.append(record)
        return tuple(records)
