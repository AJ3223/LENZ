from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence

from lenz.config import FETCH_BATCH_SIZE
from lenz.database import HistorianRepository
from lenz.models import (
    CONDITION_MATCH_ALL,
    Condition,
    QueryRequest,
    TagIdentity,
)
from lenz.trend_controls import DEFAULT_TREND_INTERVAL_SECONDS

from .calculation import calculate_series
from .catalog import (
    CatalogStore,
    equipment_identities,
    equipment_readiness,
    load_fluid_profiles,
)


U_VALUE_UNITS = "Btu/hr-ft²-°F"


def configured_u_identity(equipment: Mapping[str, Any]) -> TagIdentity:
    equipment_id = str(equipment.get("id", "")).strip()
    service = str(equipment.get("service", "")).strip()
    return TagIdentity(
        tag=f"{equipment_id} U",
        server="LENZ",
        map_name="U_VALUE",
        area=equipment_id,
        description=(
            f"Configured heat-exchanger U-value — {service}"
            if service
            else "Configured heat-exchanger U-value"
        ),
        units=U_VALUE_UNITS,
        source_kind="u_value",
        import_id=equipment_id,
        numeric=True,
    )


def configured_u_equipment(
    equipment_ids: Sequence[str],
    catalog: CatalogStore | None = None,
) -> tuple[dict[str, Any], ...]:
    store = catalog or CatalogStore()
    by_id = {str(item.get("id", "")): item for item in store.equipment}
    selected: list[dict[str, Any]] = []
    missing: list[str] = []
    for equipment_id in dict.fromkeys(str(value).strip() for value in equipment_ids):
        if not equipment_id:
            continue
        item = by_id.get(equipment_id)
        if item is None:
            missing.append(equipment_id)
            continue
        status, issues = equipment_readiness(item)
        if issues:
            raise ValueError(
                f"{equipment_id} is {status.casefold()}: {', '.join(issues)}. "
                "Update it in the U-value Equipment setup section."
            )
        selected.append(item)
    if missing:
        raise ValueError(
            "Configured U-value exchanger(s) are unavailable: "
            + ", ".join(missing)
            + ". Re-select them from the configured U-value list."
        )
    return tuple(selected)


def configured_u_identities(
    equipment_ids: Sequence[str],
    catalog: CatalogStore | None = None,
) -> tuple[TagIdentity, ...]:
    return tuple(
        configured_u_identity(item)
        for item in configured_u_equipment(equipment_ids, catalog)
    )


def configured_u_input_identities(
    equipment_ids: Sequence[str],
    catalog: CatalogStore | None = None,
) -> tuple[TagIdentity, ...]:
    unique: dict[tuple[str, str, str], TagIdentity] = {}
    for item in configured_u_equipment(equipment_ids, catalog):
        for identity in equipment_identities(item):
            unique.setdefault(identity.key, identity)
    return tuple(unique.values())


def calculate_configured_u_rows(
    equipment_ids: Sequence[str],
    source_rows: Sequence[Sequence[object]],
    *,
    catalog: CatalogStore | None = None,
) -> tuple[tuple[object, ...], ...]:
    store = catalog or CatalogStore()
    profiles = load_fluid_profiles()
    output: list[tuple[object, ...]] = []
    for item in configured_u_equipment(equipment_ids, store):
        identity = configured_u_identity(item)
        for sample in calculate_series(item, source_rows, profiles):
            output.append(
                (
                    sample.timestamp,
                    identity.tag,
                    sample.u_value,
                    identity.units,
                    identity.area,
                    identity.description,
                    identity.server,
                    identity.map_name,
                    sample.timestamp,
                )
            )
    output.sort(
        key=lambda row: (row[0], str(row[6]), str(row[7]), str(row[1]))
    )
    return tuple(output)


def read_configured_u_rows(
    repository: HistorianRepository,
    equipment_ids: Sequence[str],
    *,
    start: datetime,
    end: datetime,
    conditions: Sequence[Condition] = (),
    sample_seconds: int = DEFAULT_TREND_INTERVAL_SECONDS,
    condition_match_mode: str = CONDITION_MATCH_ALL,
) -> tuple[tuple[object, ...], ...]:
    if not equipment_ids:
        return ()
    catalog = CatalogStore()
    selected = configured_u_input_identities(equipment_ids, catalog)
    if not selected:
        raise ValueError(
            "The selected exchanger has no usable historian mappings. "
            "Update it in the U-value Equipment setup section."
        )
    request = QueryRequest(
        selected_tags=selected,
        conditions=tuple(conditions),
        start=start,
        end=end,
        sample_seconds=sample_seconds,
        condition_match_mode=condition_match_mode,
    )
    rows: list[tuple[object, ...]] = []
    with repository.stream(request) as cursor:
        while batch := cursor.fetchmany(FETCH_BATCH_SIZE):
            rows.extend(tuple(row) for row in batch)
    source_rows = rows
    return calculate_configured_u_rows(
        equipment_ids,
        source_rows,
        catalog=catalog,
    )
