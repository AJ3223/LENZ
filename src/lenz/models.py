from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .trend_controls import DEFAULT_TREND_INTERVAL_SECONDS


NON_NUMERIC_HISTORIAN_MAPS = frozenset({"IP_TEXTMAP"})
CONDITION_MATCH_ALL = "all"
CONDITION_MATCH_ANY = "any"
CONDITION_MATCH_MODES = frozenset(
    {CONDITION_MATCH_ALL, CONDITION_MATCH_ANY}
)


def normalize_condition_match_mode(value: object) -> str:
    mode = str(value or "").strip().casefold()
    if mode not in CONDITION_MATCH_MODES:
        raise ValueError(
            "Condition matching must be 'all' (AND) or 'any' (OR)."
        )
    return mode


def historian_map_is_numeric(map_name: str) -> bool:
    return map_name.strip().upper() not in NON_NUMERIC_HISTORIAN_MAPS


def historian_map_is_discrete(map_name: str) -> bool:
    """Return whether an Aspen map represents state-transition history."""
    return "DISC" in map_name.strip().upper()


@dataclass(frozen=True, order=True)
class TagIdentity:
    tag: str
    server: str
    map_name: str
    area: str = ""
    description: str = ""
    units: str = ""
    source_kind: str = "historian"
    import_id: str = ""
    numeric: bool = True

    @property
    def key(self) -> tuple[str, str, str]:
        return self.server, self.map_name, self.tag

    @property
    def display(self) -> str:
        unit = f" ({self.units})" if self.units else ""
        return f"{self.tag}{unit}  [{self.server} | {self.map_name}]"


@dataclass(frozen=True)
class Condition:
    identity: TagIdentity
    operator: str
    value: float

    @property
    def display(self) -> str:
        return f"{self.identity.tag} {self.operator} {self.value:g}"


@dataclass(frozen=True)
class QueryRequest:
    selected_tags: tuple[TagIdentity, ...]
    conditions: tuple[Condition, ...]
    start: datetime
    end: datetime
    sample_seconds: int = DEFAULT_TREND_INTERVAL_SECONDS
    condition_match_mode: str = CONDITION_MATCH_ALL


@dataclass(frozen=True)
class QuerySummary:
    result_rows: int
    matching_timestamps: int


@dataclass(frozen=True)
class ImportedRow:
    time_stamp: datetime
    identity: TagIdentity
    value_text: str
    value_num: float | None
    source_time: datetime


@dataclass(frozen=True)
class TransientImport:
    import_id: str
    kind: str
    name: str
    original_path: str
    timestamp_column: str
    source_rows: int
    tags: tuple[TagIdentity, ...]
    rows: tuple[ImportedRow, ...]
    skipped_source_rows: int = 0
