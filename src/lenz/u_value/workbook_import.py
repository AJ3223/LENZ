from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from lenz.models import historian_map_is_numeric

from .catalog import cp_ready, equipment_readiness
from .config_values import canonicalize_equipment_config
from .flow import (
    FLOW_UNIT_GPM,
    FLOW_UNIT_LB_PER_HR,
    flow_conversion_problem,
    flow_conversion_ready,
    normalize_flow_unit,
)


TEMPLATE_TITLE = "LENZ U-Value Equipment Import"
TEMPLATE_VERSION = 2
SUPPORTED_TEMPLATE_VERSIONS = frozenset({1, TEMPLATE_VERSION})
SUPPORTED_WORKBOOK_SUFFIXES = frozenset({".xlsx", ".xlsm"})
STANDARD_TAG_ROLES = (
    "hot_flow",
    "hot_temp_in",
    "hot_temp_out",
    "cold_flow",
    "cold_temp_in",
    "cold_temp_out",
    "hot_glycerine_pct",
    "cold_glycerine_pct",
)
REQUIRED_TEMPERATURE_ROLES = (
    "hot_temp_in",
    "hot_temp_out",
    "cold_temp_in",
    "cold_temp_out",
)
IGNORED_SHEET_NAMES = frozenset({"instructions"})


class EquipmentWorkbookError(ValueError):
    """Raised when an equipment workbook cannot be opened or inspected."""


@dataclass(frozen=True)
class ImportIssue:
    level: str
    message: str
    field: str = ""

    @property
    def display(self) -> str:
        return f"{self.field}: {self.message}" if self.field else self.message


@dataclass(frozen=True)
class SheetImportResult:
    sheet_name: str
    source_format: str
    equipment: dict[str, Any] | None = None
    issues: tuple[ImportIssue, ...] = ()
    skipped_reason: str = ""

    @property
    def equipment_id(self) -> str:
        return str((self.equipment or {}).get("id") or "")

    @property
    def errors(self) -> tuple[ImportIssue, ...]:
        return tuple(issue for issue in self.issues if issue.level == "error")

    @property
    def warnings(self) -> tuple[ImportIssue, ...]:
        return tuple(issue for issue in self.issues if issue.level == "warning")

    @property
    def importable(self) -> bool:
        return self.equipment is not None and not self.errors

    @property
    def status(self) -> str:
        if self.skipped_reason:
            return "Skipped"
        if self.errors:
            return "Error"
        if self.warnings:
            return "Ready with warnings"
        return "Ready"


@dataclass(frozen=True)
class WorkbookImportResult:
    path: Path
    sheets: tuple[SheetImportResult, ...]
    file_issues: tuple[ImportIssue, ...] = ()

    @property
    def importable_sheets(self) -> tuple[SheetImportResult, ...]:
        return tuple(item for item in self.sheets if item.importable)

    @property
    def rejected_sheets(self) -> tuple[SheetImportResult, ...]:
        return tuple(
            item
            for item in self.sheets
            if item.equipment is not None and not item.importable
        )

    @property
    def skipped_sheets(self) -> tuple[SheetImportResult, ...]:
        return tuple(item for item in self.sheets if item.skipped_reason)


def _clean_text(value: object) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.casefold() in {"none", "nan"} else text


def _normal_key(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _clean_text(value).casefold()).strip()


def _positive_number(value: object) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number > 0


def _optional_number(
    value: object,
    field: str,
    issues: list[ImportIssue],
    *,
    positive: bool = False,
    default: float | None = None,
    invalid_level: str = "error",
) -> float | None:
    text = _clean_text(value)
    if not text:
        return default
    if text.startswith("#"):
        issues.append(
            ImportIssue(
                invalid_level,
                f"Excel currently evaluates this cell as {text}. Enter a numeric "
                "value in the LENZ template.",
                field,
            )
        )
        return default
    try:
        number = float(text.replace(",", ""))
    except (TypeError, ValueError):
        issues.append(
            ImportIssue(
                invalid_level,
                f"Expected a number but found {text!r}.",
                field,
            )
        )
        return default
    if not math.isfinite(number):
        issues.append(ImportIssue(invalid_level, "Value must be finite.", field))
        return default
    if positive and number <= 0:
        issues.append(
            ImportIssue(invalid_level, "Value must be greater than zero.", field)
        )
        return default
    return number


def _required_number(
    value: object,
    field: str,
    issues: list[ImportIssue],
    *,
    positive: bool = False,
) -> float | None:
    if not _clean_text(value):
        issues.append(ImportIssue("error", "A value is required.", field))
        return None
    return _optional_number(value, field, issues, positive=positive)


def _boolean(
    value: object,
    field: str,
    issues: list[ImportIssue],
    *,
    default: bool = False,
) -> bool:
    if isinstance(value, bool):
        return value
    text = _clean_text(value).casefold()
    if not text:
        return default
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    issues.append(
        ImportIssue("error", "Use TRUE/YES or FALSE/NO.", field)
    )
    return default


def _binding_ready(binding: object) -> bool:
    return (
        isinstance(binding, Mapping)
        and bool(_clean_text(binding.get("tag")))
        and bool(_clean_text(binding.get("server")))
        and bool(_clean_text(binding.get("map")))
    )


def _parse_binding(
    *,
    role: str,
    tag: object,
    server: object,
    map_name: object,
    description: object,
    issues: list[ImportIssue],
    field_prefix: str,
) -> dict[str, str]:
    binding = {
        "tag": _clean_text(tag),
        "server": _clean_text(server),
        "map": _clean_text(map_name),
    }
    description_text = _clean_text(description)
    if description_text:
        binding["description"] = description_text
    # Template rows may carry server/map defaults before a tag is entered. A
    # blank tag means the mapping is intentionally absent; once a tag exists,
    # server and map become mandatory.
    present = [bool(binding[key]) for key in ("tag", "server", "map")]
    if binding["tag"] and not all(present):
        missing = [
            key for key in ("tag", "server", "map") if not binding[key]
        ]
        issues.append(
            ImportIssue(
                "error",
                "Mapping is incomplete; missing " + ", ".join(missing) + ".",
                f"{field_prefix}.{role}",
            )
        )
    if binding["map"] and not historian_map_is_numeric(binding["map"]):
        issues.append(
            ImportIssue(
                "error",
                f"{binding['map']} is not a numeric historian map.",
                f"{field_prefix}.{role}",
            )
        )
    return binding


def _cp_config(
    *,
    side: str,
    mode_value: object,
    fixed_value: object,
    percent_source_value: object,
    percent_value: object,
    percent_role_value: object,
    issues: list[ImportIssue],
) -> dict[str, Any]:
    mode_aliases = {
        "": "fixed",
        "fixed": "fixed",
        "fixed cp": "fixed",
        "glycerine water": "glycerine_water",
        "glycerin water": "glycerine_water",
        "glycerine_water": "glycerine_water",
    }
    raw_mode = _normal_key(mode_value)
    mode = mode_aliases.get(raw_mode)
    if mode is None:
        issues.append(
            ImportIssue(
                "error",
                "Use fixed or glycerine_water.",
                f"{side}_cp_mode",
            )
        )
        mode = "fixed"
    if mode == "fixed":
        return {
            "mode": "fixed",
            "value": _optional_number(
                fixed_value,
                f"{side}_cp_value",
                issues,
                positive=True,
            ),
        }

    source_aliases = {
        "": "fixed",
        "fixed": "fixed",
        "fixed percent": "fixed",
        "tag": "tag",
        "historian tag": "tag",
    }
    raw_source = _normal_key(percent_source_value)
    source = source_aliases.get(raw_source)
    if source is None:
        issues.append(
            ImportIssue(
                "error",
                "Use fixed or tag.",
                f"{side}_glycerine_percent_source",
            )
        )
        source = "fixed"
    percent = _optional_number(
        percent_value,
        f"{side}_glycerine_percent",
        issues,
    )
    if percent is not None and not 0 <= percent <= 100:
        issues.append(
            ImportIssue(
                "error",
                "Glycerine percentage must be between 0 and 100.",
                f"{side}_glycerine_percent",
            )
        )
    return {
        "mode": "glycerine_water",
        "profile": "glycerine_water_demo",
        "glycerine_percent_source": source,
        "glycerine_percent": percent,
        "glycerine_percent_tag_role": (
            _clean_text(percent_role_value) or f"{side}_glycerine_pct"
        ),
    }


def _flow_config(
    *,
    side: str,
    unit_value: object,
    density_value: object,
    issues: list[ImportIssue],
    density_invalid_level: str = "error",
) -> dict[str, Any]:
    raw_unit = _clean_text(unit_value)
    unit = normalize_flow_unit(raw_unit)
    if not unit:
        issues.append(
            ImportIssue(
                "error",
                f"Unsupported flow unit {raw_unit!r}; use lb/hr or GPM.",
                f"{side}_flow_unit",
            )
        )
        unit = FLOW_UNIT_LB_PER_HR
    density = None
    if unit == FLOW_UNIT_GPM:
        density = _optional_number(
            density_value,
            f"{side}_flow_density_lb_per_gal",
            issues,
            positive=True,
            invalid_level=density_invalid_level,
        )
    return {"unit": unit, "density_lb_per_gal": density}


def _validate_equipment(
    equipment: dict[str, Any],
    issues: list[ImportIssue],
) -> None:
    equipment_id = _clean_text(equipment.get("id"))
    if not equipment_id:
        issues.append(ImportIssue("error", "Equipment ID is required.", "equipment_id"))
    elif len(equipment_id) > 80:
        issues.append(
            ImportIssue("error", "Equipment ID must be 80 characters or fewer.", "equipment_id")
        )
    if not _clean_text(equipment.get("service")):
        issues.append(
            ImportIssue(
                "warning",
                "Service/description is blank; the exchanger will still be imported.",
                "service",
            )
        )

    tags = equipment.get("tags", {})
    if not isinstance(tags, Mapping):
        tags = {}
    for role in REQUIRED_TEMPERATURE_ROLES:
        if not _binding_ready(tags.get(role)):
            issues.append(
                ImportIssue(
                    "error",
                    "A complete numeric tag/server/map mapping is required to calculate LMTD.",
                    f"tags.{role}",
                )
            )

    usable_sides = [
        side
        for side in ("hot", "cold")
        if _binding_ready(tags.get(f"{side}_flow"))
        and flow_conversion_ready(equipment, side)
        and cp_ready(equipment, side)
    ]
    for side in ("hot", "cold"):
        if not _binding_ready(tags.get(f"{side}_flow")):
            continue
        flow_problem = flow_conversion_problem(equipment, side)
        if flow_problem:
            issues.append(
                ImportIssue(
                    "warning",
                    f"The {side}-side flow will not be used: {flow_problem}.",
                    f"{side}.flow",
                )
            )
    if not usable_sides:
        issues.append(
            ImportIssue(
                "error",
                "Configure at least one complete flow + Cp side. One-sided U "
                "calculations are supported.",
                "duty_inputs",
            )
        )
    elif len(usable_sides) == 1:
        issues.append(
            ImportIssue(
                "warning",
                f"Only the {usable_sides[0]} duty side is complete; LENZ "
                "will calculate U from that side.",
                "duty_inputs",
            )
        )

    duty_method = _clean_text(equipment.get("duty_method")).casefold() or "auto"
    if duty_method in {"hot", "cold"} and duty_method not in usable_sides:
        issues.append(
            ImportIssue(
                "error",
                f"Duty method is {duty_method}, but that side does not have a "
                "complete flow + Cp input.",
                "duty_method",
            )
        )

    normalization = equipment.get("normalization", {})
    if isinstance(normalization, Mapping) and bool(normalization.get("enabled")):
        usable_references = [
            side
            for side in usable_sides
            if _positive_number(normalization.get(f"reference_{side}_flow"))
        ]
        if not usable_references:
            issues.append(
                ImportIssue(
                    "warning",
                    "Normalization is enabled but no usable duty side has a "
                    "reference flow; calculated U will remain unnormalized.",
                    "normalization",
                )
            )

    status, readiness_issues = equipment_readiness(equipment)
    if readiness_issues:
        existing = {issue.field for issue in issues if issue.level == "error"}
        if "equipment_readiness" not in existing:
            issues.append(
                ImportIssue(
                    "error",
                    f"{status}: " + ", ".join(readiness_issues) + ".",
                    "equipment_readiness",
                )
            )
    elif status == "Ready (no clean U)":
        issues.append(
            ImportIssue(
                "warning",
                "Clean U is blank. U can be calculated, but percent-of-clean "
                "will have no default reference.",
                "clean_u",
            )
        )


def validate_imported_equipment(
    equipment: Mapping[str, Any],
) -> tuple[ImportIssue, ...]:
    """Validate an equipment setup after it is edited in the import preview."""

    issues: list[ImportIssue] = []
    _validate_equipment(dict(equipment), issues)
    return tuple(issues)


def _matrix_value(rows: Sequence[Sequence[object]], row: int, column: int) -> object:
    try:
        return rows[row - 1][column - 1]
    except IndexError:
        return None


def _template_sheet(
    sheet_name: str,
    rows: Sequence[Sequence[object]],
    workbook_name: str,
) -> SheetImportResult:
    issues: list[ImportIssue] = []
    version = _optional_number(
        _matrix_value(rows, 2, 2),
        "template_version",
        issues,
    )
    if version not in SUPPORTED_TEMPLATE_VERSIONS:
        issues.append(
            ImportIssue(
                "error",
                f"Template version {version!r} is not supported; expected 1 or "
                f"{TEMPLATE_VERSION}.",
                "template_version",
            )
        )
    equipment_id = _clean_text(_matrix_value(rows, 5, 2)).upper()
    if not equipment_id:
        return SheetImportResult(
            sheet_name=sheet_name,
            source_format=f"template-v{int(version or TEMPLATE_VERSION)}",
            skipped_reason="Blank template sheet (no Equipment ID).",
        )

    area = _required_number(
        _matrix_value(rows, 7, 2),
        "area_ft2",
        issues,
        positive=True,
    )
    correction = _required_number(
        _matrix_value(rows, 10, 2),
        "correction_factor",
        issues,
        positive=True,
    )
    flow_scale = _required_number(
        _matrix_value(rows, 11, 2),
        "flow_scale_to_lb_per_hr",
        issues,
        positive=True,
    )
    duty_aliases = {
        "": "auto",
        "auto": "auto",
        "average available sides": "auto",
        "hot": "hot",
        "hot side": "hot",
        "cold": "cold",
        "cold side": "cold",
    }
    raw_duty = _normal_key(_matrix_value(rows, 12, 2))
    duty_method = duty_aliases.get(raw_duty)
    if duty_method is None:
        issues.append(
            ImportIssue(
                "error",
                "Use auto, hot, or cold.",
                "duty_method",
            )
        )
        duty_method = "auto"

    tags: dict[str, dict[str, str]] = {}
    seen_roles: set[str] = set()
    # Rows 30-39 are the template's tag table. Rows below it contain notes and
    # provenance fields and must never be mistaken for custom tag roles.
    for row_number in range(30, min(len(rows), 39) + 1):
        role = _clean_text(_matrix_value(rows, row_number, 1)).casefold().replace(" ", "_")
        tag = _matrix_value(rows, row_number, 2)
        server = _matrix_value(rows, row_number, 3)
        map_name = _matrix_value(rows, row_number, 4)
        description = _matrix_value(rows, row_number, 5)
        if not role and not any(
            _clean_text(value) for value in (tag, server, map_name, description)
        ):
            continue
        if not role:
            issues.append(
                ImportIssue(
                    "error",
                    "A mapping row contains values but has no role.",
                    f"tags.row_{row_number}",
                )
            )
            continue
        if role in seen_roles:
            issues.append(
                ImportIssue(
                    "error",
                    "Each mapping role may appear only once per sheet.",
                    f"tags.{role}",
                )
            )
            continue
        seen_roles.add(role)
        if role not in STANDARD_TAG_ROLES:
            issues.append(
                ImportIssue(
                    "warning",
                    "This custom role will be retained, but it is not used by "
                    "the current U calculation.",
                    f"tags.{role}",
                )
            )
        tags[role] = _parse_binding(
            role=role,
            tag=tag,
            server=server,
            map_name=map_name,
            description=description,
            issues=issues,
            field_prefix="tags",
        )
    for role in STANDARD_TAG_ROLES:
        tags.setdefault(role, {"tag": "", "server": "", "map": ""})

    notes_text = _clean_text(_matrix_value(rows, 41, 2))
    source_reference = _clean_text(_matrix_value(rows, 43, 2))
    equipment: dict[str, Any] = {
        "id": equipment_id,
        "service": _clean_text(_matrix_value(rows, 6, 2)),
        "area_ft2": area,
        "clean_u": _optional_number(
            _matrix_value(rows, 8, 2), "clean_u", issues, positive=True
        ),
        "dirty_u": _optional_number(
            _matrix_value(rows, 9, 2), "dirty_u", issues, positive=True
        ),
        "correction_factor": correction,
        "spec_mtd_correction": {
            "enabled": _boolean(
                _matrix_value(rows, 23, 5),
                "spec_mtd_correction.enabled",
                issues,
            ),
            "spec_mtd_f": _optional_number(
                _matrix_value(rows, 24, 5),
                "spec_mtd_correction.spec_mtd_f",
                issues,
                positive=True,
            ),
        },
        "flow_scale_to_lb_per_hr": flow_scale,
        "duty_method": duty_method,
        "tags": tags,
        "hot": {
            "flow": _flow_config(
                side="hot",
                unit_value=_matrix_value(rows, 20, 2),
                density_value=_matrix_value(rows, 21, 2),
                issues=issues,
            ),
            "cp": _cp_config(
                side="hot",
                mode_value=_matrix_value(rows, 15, 2),
                fixed_value=_matrix_value(rows, 16, 2),
                percent_source_value=_matrix_value(rows, 17, 2),
                percent_value=_matrix_value(rows, 18, 2),
                percent_role_value=_matrix_value(rows, 19, 2),
                issues=issues,
            )
        },
        "cold": {
            "flow": _flow_config(
                side="cold",
                unit_value=_matrix_value(rows, 20, 5),
                density_value=_matrix_value(rows, 21, 5),
                issues=issues,
            ),
            "cp": _cp_config(
                side="cold",
                mode_value=_matrix_value(rows, 15, 5),
                fixed_value=_matrix_value(rows, 16, 5),
                percent_source_value=_matrix_value(rows, 17, 5),
                percent_value=_matrix_value(rows, 18, 5),
                percent_role_value=_matrix_value(rows, 19, 5),
                issues=issues,
            )
        },
        "normalization": {
            "enabled": _boolean(
                _matrix_value(rows, 23, 2),
                "normalization.enabled",
                issues,
            ),
            "exponent": _optional_number(
                _matrix_value(rows, 24, 2),
                "normalization.exponent",
                issues,
                positive=True,
                default=0.8,
            ),
            "reference_hot_flow": _optional_number(
                _matrix_value(rows, 25, 2),
                "normalization.reference_hot_flow",
                issues,
                positive=True,
            ),
            "reference_cold_flow": _optional_number(
                _matrix_value(rows, 26, 2),
                "normalization.reference_cold_flow",
                issues,
                positive=True,
            ),
        },
        "source": {
            "workbook": workbook_name,
            "sheet": sheet_name,
            "format": f"lenz-template-v{int(version or TEMPLATE_VERSION)}",
            "source_reference": source_reference,
            "tag_range": "A30:E39",
            "area_cell": "B7",
            "clean_u_cell": "B8",
        },
    }
    if notes_text:
        equipment["audit_notes"] = [notes_text]
    equipment = canonicalize_equipment_config(equipment)
    _validate_equipment(equipment, issues)
    return SheetImportResult(
        sheet_name=sheet_name,
        source_format=f"template-v{int(version or TEMPLATE_VERSION)}",
        equipment=equipment,
        issues=tuple(issues),
    )


def _sheet_rows(worksheet: Any) -> tuple[tuple[object, ...], ...]:
    return tuple(
        tuple(row)
        for row in worksheet.iter_rows(
            min_row=1,
            max_row=60,
            min_col=1,
            max_col=7,
            values_only=True,
        )
    )


def _mark_duplicate_ids(
    sheets: Sequence[SheetImportResult],
) -> tuple[SheetImportResult, ...]:
    by_id: dict[str, list[int]] = {}
    for index, item in enumerate(sheets):
        if item.equipment_id:
            by_id.setdefault(item.equipment_id.casefold(), []).append(index)
    duplicates = {key: indexes for key, indexes in by_id.items() if len(indexes) > 1}
    if not duplicates:
        return tuple(sheets)
    updated = list(sheets)
    for indexes in duplicates.values():
        names = ", ".join(updated[index].sheet_name for index in indexes)
        for index in indexes:
            issue = ImportIssue(
                "error",
                f"Equipment ID appears on multiple worksheets: {names}. Keep one "
                "sheet or give each exchanger a unique ID.",
                "equipment_id",
            )
            updated[index] = replace(
                updated[index],
                issues=(*updated[index].issues, issue),
            )
    return tuple(updated)


def read_equipment_workbook(path: Path | str) -> WorkbookImportResult:
    source = Path(path)
    if source.suffix.casefold() not in SUPPORTED_WORKBOOK_SUFFIXES:
        raise EquipmentWorkbookError(
            "Choose an .xlsx or .xlsm workbook. Old .xls files must be saved as .xlsx first."
        )
    if not source.exists():
        raise EquipmentWorkbookError(f"Workbook not found: {source}")
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(
            source,
            read_only=True,
            data_only=True,
            keep_links=False,
        )
    except Exception as exc:  # noqa: BLE001 - convert library errors for the UI
        raise EquipmentWorkbookError(
            f"Could not open {source.name}: {exc}"
        ) from exc

    results: list[SheetImportResult] = []
    try:
        for worksheet in workbook.worksheets:
            rows = _sheet_rows(worksheet)
            title = _clean_text(_matrix_value(rows, 1, 1))
            if title == TEMPLATE_TITLE:
                results.append(_template_sheet(worksheet.title, rows, source.name))
                continue
            normalized_name = worksheet.title.strip().casefold()
            if normalized_name in IGNORED_SHEET_NAMES or not any(
                _clean_text(value) for row in rows for value in row
            ):
                results.append(
                    SheetImportResult(
                        sheet_name=worksheet.title,
                        source_format="ignored",
                        skipped_reason="Instruction, support, or blank sheet.",
                    )
                )
                continue
            reason = "Worksheet is not a LENZ equipment template sheet."
            results.append(
                SheetImportResult(
                    sheet_name=worksheet.title,
                    source_format="unrecognized",
                    skipped_reason=reason,
                )
            )
    finally:
        workbook.close()

    results_tuple = _mark_duplicate_ids(results)
    file_issues: list[ImportIssue] = []
    if not any(item.equipment is not None for item in results_tuple):
        message = (
            "No filled exchanger sheets were found. Duplicate the HX Template tab, "
            "enter the equipment ID and required inputs, then import the saved workbook."
        )
        file_issues.append(
            ImportIssue(
                "error",
                message,
            )
        )
    return WorkbookImportResult(
        path=source,
        sheets=results_tuple,
        file_issues=tuple(file_issues),
    )


def save_equipment_template(path: Path) -> None:
    """Create a blank LENZ template without inheriting another workbook's metadata."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    workbook = Workbook()
    instructions = workbook.worksheets[0]
    instructions.title = "Instructions"
    instructions.append(["LENZ heat exchanger import"])
    instructions.append(["Duplicate HX Template once for each exchanger."])
    instructions.append(["Enter an equipment ID, heat-transfer area, and one complete duty side."])
    instructions.append(["Enter exact tag, server, and map names for each required role."])
    instructions.append(["Save the workbook, then review the import preview before applying it."])
    instructions.column_dimensions["A"].width = 90

    sheet = workbook.create_sheet("HX Template")
    fields = {
        "A1": TEMPLATE_TITLE, "A2": "Template version", "B2": TEMPLATE_VERSION,
        "A5": "Equipment ID", "A6": "Service", "A7": "Area (ft²)",
        "A8": "Clean U", "A9": "Dirty U", "A10": "Correction factor", "B10": 1.0,
        "A11": "Flow scale", "B11": 1.0, "A12": "Duty basis", "B12": "auto",
        "A14": "Hot side", "D14": "Cold side",
        "A15": "Cp mode", "B15": "fixed", "D15": "Cp mode", "E15": "fixed",
        "A16": "Fixed Cp", "D16": "Fixed Cp",
        "A17": "Composition source", "D17": "Composition source",
        "A18": "Fixed composition (%)", "D18": "Fixed composition (%)",
        "A19": "Composition tag role", "D19": "Composition tag role",
        "A20": "Flow unit", "B20": "lb/hr", "D20": "Flow unit", "E20": "lb/hr",
        "A21": "Density (lb/gal)", "D21": "Density (lb/gal)",
        "A23": "Normalize flow", "B23": False, "D23": "Use spec MTD", "E23": False,
        "A24": "Normalization exponent", "B24": 0.8, "D24": "Spec MTD (°F)",
        "A25": "Reference hot flow", "A26": "Reference cold flow",
        "A29": "Role", "B29": "Tag", "C29": "Server", "D29": "Map", "E29": "Description",
        "A41": "Notes", "A43": "Source reference",
    }
    for coordinate, value in fields.items():
        sheet[coordinate] = value
    for row, role in enumerate(STANDARD_TAG_ROLES, start=30):
        sheet.cell(row, 1, role)
    for column, width in zip("ABCDE", (29, 33, 22, 27, 33)):
        sheet.column_dimensions[column].width = width
    for row in (1, 14, 29):
        for cell in sheet[row]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="183A52")
    workbook.properties.creator = "LENZ"
    try:
        workbook.save(path)
    finally:
        workbook.close()
