from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from openpyxl import Workbook, load_workbook
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from lenz.models import TagIdentity


NAVY = "12324A"
TEAL = "0F766E"
PALE_TEAL = "E8F5F2"
PALE_BLUE = "E8F0F5"
PALE_AMBER = "FFF4D6"
PALE_RED = "FDECEC"
WHITE = "FFFFFF"
INK = "17212B"
MUTED = "5B6874"
LINE = "D7E0E7"
INPUT_BLUE = "DDEBFF"
FORMULA_GREEN = "E6F4EA"

THIN = Side(style="thin", color=LINE)
SECTION_BORDER = Border(bottom=Side(style="medium", color=NAVY))

ROLE_LABELS = {
    "inlet_temperature": "Side 1 temperature in",
    "outlet_temperature": "Side 1 temperature out",
    "process_flow": "Flow 1",
    "wash_signal": "Wash on / off",
    "demand_signal": "Side 2 condition",
    "production_signal": "Flow 2",
    "run_signal": "Running on / off",
    "utility_pressure": "Side 2 pressure",
    "controller_output": "Side 2 control",
    "utility_path_signal": "Side 2 path open",
}

RAW_ROLE_ORDER = (
    "inlet_temperature",
    "outlet_temperature",
    "process_flow",
    "wash_signal",
    "demand_signal",
    "production_signal",
    "run_signal",
    "utility_pressure",
    "controller_output",
    "utility_path_signal",
)

RAW_CSV_COLUMNS = (
    "inlet_temperature",
    "outlet_temperature",
    "process_flow",
    "wash_signal",
    "demand_signal",
    "production_signal",
    "run_signal",
    "utility_pressure",
    "controller_output",
    "utility_path_signal",
)


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists() or path.stat().st_size == 0:
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def _number(value: Any) -> float | int | None:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return int(parsed) if parsed.is_integer() else parsed


def _bool(value: Any) -> bool | None:
    if value in (None, ""):
        return None
    return str(value).strip().casefold() in {"true", "1", "yes"}


def _datetime(value: Any) -> datetime | str | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return str(value)


def _safe_formula_sheet(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def _identity_header(role: str, identity: TagIdentity | None) -> str:
    label = ROLE_LABELS.get(role, role.replace("_", " ").title())
    if identity is None:
        return f"{label} — unavailable"
    return (
        f"{label} — {identity.tag} "
        f"[{identity.server} | {identity.map_name}]"
    )


def _title(ws, title: str, subtitle: str, end_column: int) -> None:
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=end_column)
    cell = ws.cell(1, 1, title)
    cell.fill = PatternFill("solid", fgColor=NAVY)
    cell.font = Font(name="Segoe UI", size=18, bold=True, color=WHITE)
    cell.alignment = Alignment(vertical="center")
    ws.row_dimensions[1].height = 34
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=end_column)
    sub = ws.cell(2, 1, subtitle)
    sub.fill = PatternFill("solid", fgColor=NAVY)
    sub.font = Font(name="Segoe UI", size=10, color="DCE8F0")
    sub.alignment = Alignment(wrap_text=True, vertical="center")
    ws.row_dimensions[2].height = 28
    ws.sheet_view.showGridLines = False


def _section(ws, row: int, text: str, end_column: int) -> None:
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=end_column)
    cell = ws.cell(row, 1, text)
    cell.font = Font(name="Segoe UI", size=12, bold=True, color=NAVY)
    cell.border = SECTION_BORDER
    cell.alignment = Alignment(vertical="center")
    ws.row_dimensions[row].height = 25


def _header(row: Iterable[Any], ws, row_number: int) -> None:
    for column, value in enumerate(row, start=1):
        cell = ws.cell(row_number, column, value)
        cell.fill = PatternFill("solid", fgColor=PALE_BLUE)
        cell.font = Font(name="Segoe UI", size=10, bold=True, color=NAVY)
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        cell.border = Border(bottom=THIN)


def _style_data_area(ws, start_row: int, end_row: int, end_column: int) -> None:
    if end_row < start_row:
        return
    for row in ws.iter_rows(
        min_row=start_row, max_row=end_row, min_col=1, max_col=end_column
    ):
        for cell in row:
            cell.font = Font(name="Segoe UI", size=9, color=INK)
            cell.alignment = Alignment(vertical="top")


def _fit_columns(ws, widths: dict[int, float], default: float = 14) -> None:
    max_column = max(ws.max_column, max(widths, default=0))
    for column in range(1, max_column + 1):
        # Mutating the worksheet-owned dimension preserves the column index in
        # the generated XML. Desktop Excel otherwise normalizes the width back
        # to its default when it opens and saves the workbook.
        ws.column_dimensions[get_column_letter(column)].width = widths.get(
            column, default
        )


def _write_dict_rows(
    ws,
    start_row: int,
    rows: list[dict[str, Any]],
    columns: list[tuple[str, str]],
) -> int:
    _header([label for _key, label in columns], ws, start_row)
    for offset, row in enumerate(rows, start=1):
        for column, (key, _label) in enumerate(columns, start=1):
            value: Any = row.get(key)
            if key.endswith("_start") or key.endswith("_end") or key.endswith("_alarm"):
                value = _datetime(value)
            elif key not in {"check", "wash_event_type", "invalid_reason"}:
                parsed = _number(value)
                value = parsed if parsed is not None else value
            ws.cell(start_row + offset, column, value)
    return start_row + len(rows)


def _formula_row_fill(ws, row: int, start_column: int, end_column: int) -> None:
    for cell in ws.iter_rows(
        min_row=row, max_row=row, min_col=start_column, max_col=end_column
    ):
        for item in cell:
            item.fill = PatternFill("solid", fgColor=FORMULA_GREEN)


def write_event_study_workbook(
    destination: Path,
    *,
    summary: dict[str, Any],
    roles: dict[str, TagIdentity | None],
    analysis_data_path: Path,
    wash_events: list[dict[str, Any]],
    recovery_events: list[dict[str, Any]],
    clean_candidates: list[dict[str, Any]],
    warning_candidates: list[dict[str, Any]],
    all_timing_events: list[dict[str, Any]],
    degradation_rows: list[dict[str, Any]],
    data_quality_rows: list[dict[str, Any]],
) -> Path:
    """Create an auditable workbook with raw values and visible Excel formulas."""

    workbook = Workbook()
    workbook.remove(workbook.active)
    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True
    workbook.calculation.calcMode = "auto"

    summary_ws = workbook.create_sheet("Summary")
    config_ws = workbook.create_sheet("Configuration")
    tags_ws = workbook.create_sheet("Tag Dictionary")
    raw_ws = workbook.create_sheet("Raw Data")
    calc_ws = workbook.create_sheet("Calculations")
    washes_ws = workbook.create_sheet("Wash Events")
    recovery_ws = workbook.create_sheet("Wash Results")
    threshold_detail_ws = workbook.create_sheet("Threshold Detail")
    threshold_ws = workbook.create_sheet("Threshold Evidence")
    warning_ws = workbook.create_sheet("Warning Evidence")
    timing_ws = workbook.create_sheet("Timing Detail")
    degradation_ws = workbook.create_sheet("Cycle Degradation")
    quality_ws = workbook.create_sheet("Data Quality")
    exclusions_ws = workbook.create_sheet("Exclusions")

    metadata = summary["metadata"]
    settings = summary["settings"]
    unit = summary["tags"]["outlet_temperature"].get("units") or "temperature units"
    generated = datetime.now().replace(microsecond=0)

    # Configuration: all assumptions are visible and editable.
    _title(
        config_ws,
        "Side 1 / Side 2 Study Configuration",
        "Blue cells are engineer-controlled assumptions. Formula sheets reference these cells.",
        4,
    )
    _header(["Setting", "Value", "Unit / state", "Meaning"], config_ws, 4)
    config_rows = [
        ("Equipment ID", metadata["asset_id"], "", "Unique equipment identifier"),
        ("Study name", metadata["study_name"], "", "Saved study name"),
        ("Service", str(settings["service"]).title(), "Heating / Cooling", "Direction used for temperature change"),
        ("Minimum Flow 1", settings["minimum_process_flow"], roles["process_flow"].units, "Rows below Flow 1 are invalid"),
        ("Full wash duration", settings["full_wash_minutes"], "minutes", "Minimum continuous wash signal duration"),
        ("Side 2 operator", settings.get("demand_operator", ">="), "", "Optional Side 2 condition"),
        ("Side 2 value", settings.get("demand_value"), roles.get("demand_signal").units if roles.get("demand_signal") else "", "Blank means no Side 2 condition"),
        ("Flow 2 operator", settings.get("production_operator", ">="), "", "Optional Flow 2 condition"),
        ("Flow 2 value", settings.get("production_value"), roles.get("production_signal").units if roles.get("production_signal") else "", "Blank means no Flow 2 condition"),
        ("Wash active state", settings.get("wash_active_when", "high").title(), "High / Low", "State that means washing"),
        ("Running active state", settings.get("run_active_when", "high").title(), "High / Low", "State that means the equipment is operating"),
        ("Side 2 path active state", settings.get("utility_path_active_when", "high").title(), "High / Low", "State that means the Side 2 path is available"),
        ("Candidate minimum", settings["candidate_minimum"], unit, "Lowest cleaning candidate tested"),
        ("Candidate maximum", settings["candidate_maximum"], unit, "Highest cleaning candidate tested"),
        ("Candidate step", settings["candidate_step"], unit, "Candidate increment"),
        ("Useful recovery", settings["meaningful_recovery"], unit, "Recovery must exceed this value"),
        ("Desired warning time", settings["warning_target_hours"], "hours", "Planning candidate objective"),
        ("Persistence", settings["persistence_minutes"], "minutes", "How long a threshold must persist"),
        ("Minimum operating cycle", settings["minimum_cycle_minutes"], "minutes", "Short operating periods are excluded"),
        ("Minimum comparable data", settings["minimum_comparable_minutes"], "minutes", "Data required for a cycle comparison"),
        ("Minimum washes on each side", settings.get("minimum_candidate_washes", 5), "washes", "Evidence required below and above a cleaning candidate"),
        ("Python cleaning candidate", summary.get("selected_clean_threshold"), unit, "Reference result from the application"),
        ("Python planning candidate", summary.get("selected_warning_threshold"), unit, "Reference result from the application"),
        ("Python median warning time", summary.get("median_warning_lead_hours"), "hours", "Reference result from the application"),
        ("Historian source", summary["source"], "", "Live connection is read-only"),
        ("Study start", _datetime(summary["start"]), "", "First requested timestamp"),
        ("Study end", _datetime(summary["end"]), "", "Last requested timestamp"),
        ("Workbook generated", generated, "", "Export creation time"),
    ]
    for row_number, row in enumerate(config_rows, start=5):
        for column, value in enumerate(row, start=1):
            config_ws.cell(row_number, column, value)
        config_ws.cell(row_number, 2).fill = PatternFill("solid", fgColor=INPUT_BLUE)
    _style_data_area(config_ws, 5, 4 + len(config_rows), 4)
    for row in range(5, 5 + len(config_rows)):
        config_ws.cell(row, 2).alignment = Alignment(
            wrap_text=True, vertical="top"
        )
        config_ws.cell(row, 4).alignment = Alignment(
            wrap_text=True, vertical="top"
        )
        config_ws.row_dimensions[row].height = 30
    config_ws.freeze_panes = "A5"
    config_ws.auto_filter.ref = f"A4:D{4 + len(config_rows)}"
    _fit_columns(config_ws, {1: 31, 2: 34, 3: 20, 4: 58})

    config_cells = {label: row for row, (label, *_rest) in enumerate(config_rows, start=5)}

    # Tag dictionary.
    _title(
        tags_ws,
        "Historian Tag Dictionary",
        "Every selected measurement retains its exact tag, server, map, unit, description, and study role.",
        8,
    )
    tag_headers = [
        "Role",
        "Required?",
        "Tag",
        "Server",
        "Map",
        "Unit",
        "Area",
        "Description",
    ]
    _header(tag_headers, tags_ws, 4)
    for row_number, role in enumerate(RAW_ROLE_ORDER, start=5):
        identity = roles.get(role)
        values = [
            ROLE_LABELS[role],
            "Yes" if role in RAW_ROLE_ORDER[:4] else "No",
            identity.tag if identity else "Unavailable",
            identity.server if identity else "",
            identity.map_name if identity else "",
            identity.units if identity else "",
            identity.area if identity else "",
            identity.description if identity else "",
        ]
        for column, value in enumerate(values, start=1):
            tags_ws.cell(row_number, column, value)
    _style_data_area(tags_ws, 5, 14, 8)
    tags_ws.freeze_panes = "A5"
    tags_ws.auto_filter.ref = "A4:H14"
    _fit_columns(tags_ws, {1: 30, 2: 12, 3: 19, 4: 19, 5: 26, 6: 14, 7: 12, 8: 68})

    # Raw values and formula-audit calculations are written in one streaming pass.
    _title(
        raw_ws,
        "Raw Historian Data",
        "Values only. No interpolation or gap filling. Exact identities are shown in the column headings and Tag Dictionary.",
        11,
    )
    raw_headers = ["Timestamp"] + [
        _identity_header(role, roles.get(role)) for role in RAW_ROLE_ORDER
    ]
    _header(raw_headers, raw_ws, 4)

    _title(
        calc_ws,
        "Formula Audit",
        "Green columns are Excel formulas. Python columns are retained only for reconciliation and event tracing.",
        13,
    )
    calc_headers = [
        "Timestamp",
        "Excel temperature change",
        "Python temperature change",
        "Difference",
        "Excel flow valid",
        "Excel wash active",
        "Excel running valid",
        "Excel Side 2 path valid",
        "Excel comparable gate",
        "Excel base-row valid",
        "Python data valid",
        "Python invalid reason",
        "Python wash event ID",
    ]
    _header(calc_headers, calc_ws, 4)

    exclusions: list[list[Any]] = []
    raw_count = 0
    with analysis_data_path.open("r", encoding="utf-8-sig", newline="") as handle:
        for raw_count, source_row in enumerate(csv.DictReader(handle), start=1):
            excel_row = raw_count + 4
            raw_values: list[Any] = [_datetime(source_row["timestamp"])]
            raw_values.extend(_number(source_row[column]) for column in RAW_CSV_COLUMNS)
            raw_ws.append(raw_values)

            service_ref = f"{_safe_formula_sheet('Configuration')}!$B${config_cells['Service']}"
            minimum_flow_ref = (
                f"{_safe_formula_sheet('Configuration')}!$B$"
                f"{config_cells['Minimum Flow 1']}"
            )
            demand_op_ref = f"{_safe_formula_sheet('Configuration')}!$B${config_cells['Side 2 operator']}"
            demand_value_ref = f"{_safe_formula_sheet('Configuration')}!$B${config_cells['Side 2 value']}"
            production_op_ref = f"{_safe_formula_sheet('Configuration')}!$B${config_cells['Flow 2 operator']}"
            production_value_ref = f"{_safe_formula_sheet('Configuration')}!$B${config_cells['Flow 2 value']}"
            wash_state_ref = f"{_safe_formula_sheet('Configuration')}!$B${config_cells['Wash active state']}"
            run_state_ref = f"{_safe_formula_sheet('Configuration')}!$B${config_cells['Running active state']}"
            utility_state_ref = f"{_safe_formula_sheet('Configuration')}!$B${config_cells['Side 2 path active state']}"
            raw_ref = _safe_formula_sheet("Raw Data")
            temperature_formula = (
                f'=IF(OR({raw_ref}!B{excel_row}="",{raw_ref}!C{excel_row}=""),"",'
                f'IF({service_ref}="Heating",{raw_ref}!C{excel_row}-{raw_ref}!B{excel_row},'
                f"{raw_ref}!B{excel_row}-{raw_ref}!C{excel_row}))"
            )
            demand_test = (
                f'IF(OR({raw_ref}!F{excel_row}="",{demand_value_ref}=""),TRUE,'
                f'IF({demand_op_ref}=">=",{raw_ref}!F{excel_row}>={demand_value_ref},'
                f'IF({demand_op_ref}=">",{raw_ref}!F{excel_row}>{demand_value_ref},'
                f'IF({demand_op_ref}="<=",{raw_ref}!F{excel_row}<={demand_value_ref},'
                f"{raw_ref}!F{excel_row}<{demand_value_ref}))))"
            )
            production_test = (
                f'IF(OR({raw_ref}!G{excel_row}="",{production_value_ref}=""),TRUE,'
                f'IF({production_op_ref}=">=",{raw_ref}!G{excel_row}>={production_value_ref},'
                f'IF({production_op_ref}=">",{raw_ref}!G{excel_row}>{production_value_ref},'
                f'IF({production_op_ref}="<=",{raw_ref}!G{excel_row}<={production_value_ref},'
                f"{raw_ref}!G{excel_row}<{production_value_ref}))))"
            )
            calculations = [
                f"={raw_ref}!A{excel_row}",
                temperature_formula,
                _number(source_row["temperature_change"]),
                f'=IF(OR(B{excel_row}="",C{excel_row}=""),"",B{excel_row}-C{excel_row})',
                f'=IF({raw_ref}!D{excel_row}="","",--({raw_ref}!D{excel_row}>={minimum_flow_ref}))',
                f'=IF({raw_ref}!E{excel_row}="","",--(IF({wash_state_ref}="High",{raw_ref}!E{excel_row}>0.5,{raw_ref}!E{excel_row}<=0.5)))',
                f'=IF({raw_ref}!H{excel_row}="",1,--(IF({run_state_ref}="High",{raw_ref}!H{excel_row}>0.5,{raw_ref}!H{excel_row}<=0.5)))',
                f'=IF({raw_ref}!K{excel_row}="",1,--(IF({utility_state_ref}="High",{raw_ref}!K{excel_row}>0.5,{raw_ref}!K{excel_row}<=0.5)))',
                f"=--(AND({demand_test},{production_test}))",
                (
                    f'=--(AND({raw_ref}!B{excel_row}<>"",{raw_ref}!C{excel_row}<>"",'
                    f'{raw_ref}!D{excel_row}<>"",{raw_ref}!E{excel_row}<>"",'
                    f'E{excel_row}=1,B{excel_row}>0,G{excel_row}=1,H{excel_row}=1,F{excel_row}=0))'
                ),
                _bool(source_row["data_valid"]),
                source_row["invalid_reason"],
                _number(source_row["wash_event_id"]),
            ]
            calc_ws.append(calculations)
            if source_row["invalid_reason"]:
                exclusions.append(
                    [
                        _datetime(source_row["timestamp"]),
                        source_row["invalid_reason"],
                        _number(source_row["temperature_change"]),
                        _number(source_row["process_flow"]),
                        _number(source_row["wash_event_id"]),
                    ]
                )

    raw_last = 4 + raw_count
    raw_ws.freeze_panes = "B5"
    raw_ws.auto_filter.ref = f"A4:K{raw_last}"
    raw_ws.column_dimensions["A"].width = 21
    for column in range(2, 12):
        raw_ws.column_dimensions[get_column_letter(column)].width = 31
    for cell in raw_ws[4]:
        cell.alignment = Alignment(wrap_text=True, vertical="center")
    raw_ws.row_dimensions[4].height = 58
    raw_ws.column_dimensions["A"].width = 21
    for cell in raw_ws["A"][4:]:
        cell.number_format = "yyyy-mm-dd hh:mm:ss"

    calc_ws.freeze_panes = "B5"
    calc_ws.auto_filter.ref = f"A4:M{raw_last}"
    _formula_row_fill(calc_ws, 5, 1, 10)
    for row in range(6, raw_last + 1):
        for column in (1, 2, 4, 5, 6, 7, 8, 9, 10):
            calc_ws.cell(row, column).fill = PatternFill("solid", fgColor=FORMULA_GREEN)
    calc_ws.conditional_formatting.add(
        f"D5:D{raw_last}",
        CellIsRule(
            operator="notBetween",
            formula=["-0.000001", "0.000001"],
            fill=PatternFill("solid", fgColor=PALE_RED),
        ),
    )
    calc_ws.column_dimensions["A"].width = 21
    for column in range(2, 14):
        calc_ws.column_dimensions[get_column_letter(column)].width = 22
    calc_ws.column_dimensions["L"].width = 42
    for cell in calc_ws["A"][4:]:
        cell.number_format = "yyyy-mm-dd hh:mm:ss"

    # Event-level source tables.
    _title(
        washes_ws,
        "Detected Wash Activations",
        "Every wash-signal activation is retained, including short tests and partial washes.",
        6,
    )
    wash_columns = [
        ("event_id", "Event ID"),
        ("wash_start", "Wash start"),
        ("wash_end", "Wash end"),
        ("wash_duration_minutes", "Duration (min)"),
        ("wash_event_type", "Classification"),
        ("", "Full wash formula"),
    ]
    wash_last = _write_dict_rows(washes_ws, 4, wash_events, wash_columns[:-1])
    washes_ws.cell(4, 6, "Full wash formula")
    washes_ws.cell(4, 6).fill = PatternFill("solid", fgColor=PALE_BLUE)
    washes_ws.cell(4, 6).font = Font(bold=True, color=NAVY)
    for row in range(5, wash_last + 1):
        washes_ws.cell(
            row,
            6,
            f'=--(D{row}>={_safe_formula_sheet("Configuration")}!$B${config_cells["Full wash duration"]})',
        )
        washes_ws.cell(row, 6).fill = PatternFill("solid", fgColor=FORMULA_GREEN)
    washes_ws.freeze_panes = "A5"
    washes_ws.auto_filter.ref = f"A4:F{wash_last}"
    for row in range(5, wash_last + 1):
        for column in (2, 3):
            washes_ws.cell(row, column).number_format = "yyyy-mm-dd hh:mm:ss"
    _fit_columns(washes_ws, {1: 12, 2: 24, 3: 24, 4: 18, 5: 30, 6: 18})

    _title(
        recovery_ws,
        "Wash-by-Wash Recovery Results",
        "One comparable operating-cycle pair per analyzed full wash. Formula recovery must reconcile to Python recovery.",
        17,
    )
    recovery_columns = [
        ("cycle_id", "Cycle ID"),
        ("cycle_start", "Cycle start"),
        ("cycle_end", "Cycle end"),
        ("wash_after_cycle", "Wash after cycle"),
        ("performance_before", f"Temperature change before ({unit})"),
        ("performance_after", f"Temperature change after ({unit})"),
        ("performance_recovery", f"Python recovery ({unit})"),
        ("", f"Excel recovery ({unit})"),
        ("", "Recovery difference"),
        ("flow_before", "Flow 1 before"),
        ("flow_after", "Flow 1 after"),
        ("pressure_before", "Side 2 pressure before"),
        ("pressure_after", "Side 2 pressure after"),
        ("production_before", "Flow 2 before"),
        ("production_after", "Flow 2 after"),
        ("output_before", "Controller output before"),
        ("output_after", "Controller output after"),
    ]
    recovery_value_columns = [column for column in recovery_columns if column[0]]
    recovery_last = _write_dict_rows(
        recovery_ws, 4, recovery_events, recovery_value_columns
    )
    # Move value columns after G to their intended positions and add formulas.
    # The write helper wrote all source columns contiguously; rewrite the final layout.
    recovery_ws.delete_rows(4, recovery_last - 3)
    _header([label for _key, label in recovery_columns], recovery_ws, 4)
    for row_number, row in enumerate(recovery_events, start=5):
        source_values = [
            row.get("cycle_id"),
            _datetime(row.get("cycle_start")),
            _datetime(row.get("cycle_end")),
            row.get("wash_after_cycle"),
            _number(row.get("performance_before")),
            _number(row.get("performance_after")),
            _number(row.get("performance_recovery")),
            f"=F{row_number}-E{row_number}",
            f"=H{row_number}-G{row_number}",
            _number(row.get("flow_before")),
            _number(row.get("flow_after")),
            _number(row.get("pressure_before")),
            _number(row.get("pressure_after")),
            _number(row.get("production_before")),
            _number(row.get("production_after")),
            _number(row.get("output_before")),
            _number(row.get("output_after")),
        ]
        for column, value in enumerate(source_values, start=1):
            recovery_ws.cell(row_number, column, value)
        for column in (8, 9):
            recovery_ws.cell(row_number, column).fill = PatternFill(
                "solid", fgColor=FORMULA_GREEN
            )
    recovery_last = 4 + len(recovery_events)
    recovery_ws.freeze_panes = "E5"
    recovery_ws.auto_filter.ref = f"A4:Q{recovery_last}"
    for row in range(5, recovery_last + 1):
        for column in (2, 3):
            recovery_ws.cell(row, column).number_format = "yyyy-mm-dd hh:mm:ss"
        for column in range(5, 18):
            recovery_ws.cell(row, column).number_format = "0.000"
    _fit_columns(
        recovery_ws,
        {1: 11, 2: 24, 3: 24, 4: 22, 5: 24, 6: 24, 7: 20, 8: 20, 9: 18},
        18,
    )

    # Formula helper table: every cleaning candidate crossed with every wash result.
    # Explicit row ranks avoid opaque array formulas and work in older desktop Excel.
    _title(
        threshold_detail_ws,
        "Cleaning Threshold Calculation Detail",
        "Formula-expanded candidate-by-wash evidence. Rank columns provide the auditable conditional median used by Threshold Evidence.",
        8,
    )
    threshold_detail_headers = [
        f"Candidate ({unit})",
        "Cycle ID",
        f"Temperature change before ({unit})",
        f"Excel recovery ({unit})",
        "Below candidate?",
        "Recovery rank below",
        "At/above candidate?",
        "Recovery rank at/above",
    ]
    _header(threshold_detail_headers, threshold_detail_ws, 4)
    detail_rows = len(clean_candidates) * len(recovery_events)
    threshold_detail_last = max(4 + detail_rows, 5)
    detail_row = 5
    for candidate in clean_candidates:
        for recovery_index, _event in enumerate(recovery_events, start=5):
            threshold_detail_ws.cell(
                detail_row, 1, _number(candidate["threshold"])
            )
            threshold_detail_ws.cell(
                detail_row,
                2,
                f"={_safe_formula_sheet('Wash Results')}!A{recovery_index}",
            )
            threshold_detail_ws.cell(
                detail_row,
                3,
                f"={_safe_formula_sheet('Wash Results')}!E{recovery_index}",
            )
            threshold_detail_ws.cell(
                detail_row,
                4,
                f"={_safe_formula_sheet('Wash Results')}!H{recovery_index}",
            )
            threshold_detail_ws.cell(
                detail_row, 5, f"=--(C{detail_row}<A{detail_row})"
            )
            threshold_detail_ws.cell(
                detail_row,
                6,
                (
                    f'=IF(E{detail_row}=0,"",'
                    f'COUNTIFS($A$5:$A${threshold_detail_last},A{detail_row},'
                    f'$E$5:$E${threshold_detail_last},1,$D$5:$D${threshold_detail_last},"<"&D{detail_row})+'
                    f'COUNTIFS($A$5:A{detail_row},A{detail_row},$E$5:E{detail_row},1,'
                    f'$D$5:D{detail_row},D{detail_row}))'
                ),
            )
            threshold_detail_ws.cell(
                detail_row, 7, f"=--(C{detail_row}>=A{detail_row})"
            )
            threshold_detail_ws.cell(
                detail_row,
                8,
                (
                    f'=IF(G{detail_row}=0,"",'
                    f'COUNTIFS($A$5:$A${threshold_detail_last},A{detail_row},'
                    f'$G$5:$G${threshold_detail_last},1,$D$5:$D${threshold_detail_last},"<"&D{detail_row})+'
                    f'COUNTIFS($A$5:A{detail_row},A{detail_row},$G$5:G{detail_row},1,'
                    f'$D$5:D{detail_row},D{detail_row}))'
                ),
            )
            _formula_row_fill(threshold_detail_ws, detail_row, 2, 8)
            detail_row += 1
    threshold_detail_ws.freeze_panes = "C5"
    threshold_detail_ws.auto_filter.ref = f"A4:H{threshold_detail_last}"
    _fit_columns(
        threshold_detail_ws,
        {1: 20, 2: 12, 3: 28, 4: 22, 5: 18, 6: 21, 7: 21, 8: 24},
    )

    # Formula-driven cleaning threshold evidence.
    _title(
        threshold_ws,
        "Cleaning Threshold Evidence",
        "Each row independently recalculates the evidence from Wash Results. The selected row follows the same ranking as Python.",
        14,
    )
    threshold_headers = [
        f"Candidate ({unit})",
        "Washes below",
        "Useful recoveries",
        "Success rate",
        "Average recovery",
        "Median recovery",
        "Minimum recovery",
        "Maximum recovery",
        "Washes at/above",
        "Median recovery at/above",
        "Median separation",
        "Eligible?",
        "Ranking key",
        "Selected?",
    ]
    _header(threshold_headers, threshold_ws, 4)
    recovery_start = 5
    recovery_end = max(recovery_last, 5)
    candidate_end = max(4 + len(clean_candidates), 5)
    useful_ref = f"{_safe_formula_sheet('Configuration')}!$B${config_cells['Useful recovery']}"
    count_ref = f"{_safe_formula_sheet('Configuration')}!$B${config_cells['Minimum washes on each side']}"
    recovery_database = (
        f"{_safe_formula_sheet('Wash Results')}!$E$4:$H${recovery_end}"
    )
    recovery_field_header = recovery_ws["E4"].value
    for candidate_index, candidate in enumerate(clean_candidates):
        row_number = 5 + candidate_index
        criteria_row = 4 + candidate_index * 2
        threshold_ws.cell(row_number, 1, _number(candidate["threshold"]))
        threshold_ws.cell(criteria_row, 16, recovery_field_header)
        threshold_ws.cell(criteria_row + 1, 16, f'="<"&A{row_number}')
        threshold_ws.cell(criteria_row, 17, recovery_field_header)
        threshold_ws.cell(criteria_row + 1, 17, f'=">="&A{row_number}')
        before_range = f"{_safe_formula_sheet('Wash Results')}!$E${recovery_start}:$E${recovery_end}"
        recovery_range = f"{_safe_formula_sheet('Wash Results')}!$H${recovery_start}:$H${recovery_end}"
        threshold_ws.cell(row_number, 2, f'=COUNTIF({before_range},"<"&A{row_number})')
        threshold_ws.cell(
            row_number,
            3,
            f'=COUNTIFS({before_range},"<"&A{row_number},{recovery_range},">"&{useful_ref})',
        )
        threshold_ws.cell(row_number, 4, f'=IFERROR(C{row_number}/B{row_number},"")')
        threshold_ws.cell(
            row_number,
            5,
            f'=IFERROR(AVERAGEIF({before_range},"<"&A{row_number},{recovery_range}),"")',
        )
        threshold_ws.cell(
            row_number,
            6,
            (
                f'=IFERROR(AVERAGE('
                f'SUMIFS({_safe_formula_sheet("Threshold Detail")}!$D$5:$D${threshold_detail_last},'
                f'{_safe_formula_sheet("Threshold Detail")}!$A$5:$A${threshold_detail_last},A{row_number},'
                f'{_safe_formula_sheet("Threshold Detail")}!$F$5:$F${threshold_detail_last},INT((B{row_number}+1)/2)),'
                f'SUMIFS({_safe_formula_sheet("Threshold Detail")}!$D$5:$D${threshold_detail_last},'
                f'{_safe_formula_sheet("Threshold Detail")}!$A$5:$A${threshold_detail_last},A{row_number},'
                f'{_safe_formula_sheet("Threshold Detail")}!$F$5:$F${threshold_detail_last},INT((B{row_number}+2)/2))),"")'
            ),
        )
        threshold_ws.cell(
            row_number,
            7,
            f'=IFERROR(DMIN({recovery_database},4,$P${criteria_row}:$P${criteria_row + 1}),"")',
        )
        threshold_ws.cell(
            row_number,
            8,
            f'=IFERROR(DMAX({recovery_database},4,$P${criteria_row}:$P${criteria_row + 1}),"")',
        )
        threshold_ws.cell(row_number, 9, f'=COUNTIF({before_range},">="&A{row_number})')
        threshold_ws.cell(
            row_number,
            10,
            (
                f'=IFERROR(AVERAGE('
                f'SUMIFS({_safe_formula_sheet("Threshold Detail")}!$D$5:$D${threshold_detail_last},'
                f'{_safe_formula_sheet("Threshold Detail")}!$A$5:$A${threshold_detail_last},A{row_number},'
                f'{_safe_formula_sheet("Threshold Detail")}!$H$5:$H${threshold_detail_last},INT((I{row_number}+1)/2)),'
                f'SUMIFS({_safe_formula_sheet("Threshold Detail")}!$D$5:$D${threshold_detail_last},'
                f'{_safe_formula_sheet("Threshold Detail")}!$A$5:$A${threshold_detail_last},A{row_number},'
                f'{_safe_formula_sheet("Threshold Detail")}!$H$5:$H${threshold_detail_last},INT((I{row_number}+2)/2))),"")'
            ),
        )
        threshold_ws.cell(row_number, 11, f'=IFERROR(F{row_number}-J{row_number},"")')
        threshold_ws.cell(
            row_number,
            12,
            f'=AND(B{row_number}>={count_ref},I{row_number}>={count_ref},ISNUMBER(F{row_number}),ISNUMBER(J{row_number}))',
        )
        threshold_ws.cell(
            row_number,
            13,
            f'=IF(L{row_number},D{row_number}*1000000000+K{row_number}*1000000+B{row_number},-1E+99)',
        )
        threshold_ws.cell(
            row_number,
            14,
            f'=AND(L{row_number},M{row_number}=MAX($M$5:$M${candidate_end}))',
        )
        _formula_row_fill(threshold_ws, row_number, 2, 14)
    threshold_ws.freeze_panes = "A5"
    threshold_ws.auto_filter.ref = f"A4:N{candidate_end}"
    threshold_ws.column_dimensions["A"].width = 20
    for column in range(2, 15):
        threshold_ws.column_dimensions[get_column_letter(column)].width = 19
    for row in range(5, candidate_end + 1):
        threshold_ws.cell(row, 4).number_format = "0.0%"
    threshold_ws.column_dimensions["P"].hidden = True
    threshold_ws.column_dimensions["Q"].hidden = True

    # Timing detail and formula-driven planning threshold evidence.
    _title(
        timing_ws,
        "Threshold Timing Detail",
        "One row per candidate and operating cycle. These source rows support the Warning Evidence formulas.",
        11,
    )
    timing_columns = [
        ("warning_threshold", "Planning candidate"),
        ("clean_threshold", "Cleaning candidate"),
        ("cycle_id", "Cycle ID"),
        ("cycle_start", "Cycle start"),
        ("cycle_end", "Cycle end"),
        ("warning_alarm", "Planning alarm"),
        ("clean_alarm", "Cleaning alarm"),
        ("warning_lead_hours", "Warning lead (h)"),
        ("hours_from_clean_to_cycle_end", "Clean to cycle end (h)"),
        ("wash_before_cycle", "Wash before cycle"),
        ("", "Lead rank within candidate"),
    ]
    timing_last = _write_dict_rows(
        timing_ws, 4, all_timing_events, timing_columns[:-1]
    )
    timing_ws.cell(4, 11, "Lead rank within candidate")
    timing_ws.cell(4, 11).fill = PatternFill("solid", fgColor=PALE_BLUE)
    timing_ws.cell(4, 11).font = Font(bold=True, color=NAVY)
    for row in range(5, timing_last + 1):
        timing_ws.cell(
            row,
            11,
            (
                f'=IF(H{row}="","",'
                f'COUNTIFS($A$5:$A${timing_last},A{row},$B$5:$B${timing_last},B{row},'
                f'$H$5:$H${timing_last},"<"&H{row})+'
                f'COUNTIFS($A$5:A{row},A{row},$B$5:B{row},B{row},$H$5:H{row},H{row}))'
            ),
        )
        timing_ws.cell(row, 11).fill = PatternFill(
            "solid", fgColor=FORMULA_GREEN
        )
    timing_ws.freeze_panes = "D5"
    timing_ws.auto_filter.ref = f"A4:J{timing_last}"
    for row in range(5, timing_last + 1):
        for column in (4, 5, 6, 7):
            timing_ws.cell(row, column).number_format = "yyyy-mm-dd hh:mm:ss"
        for column in (8, 9):
            timing_ws.cell(row, column).number_format = "0.00"
    _fit_columns(timing_ws, {1: 18, 2: 18, 3: 11, 4: 24, 5: 24, 6: 24, 7: 24}, 20)

    _title(
        warning_ws,
        "Planning Threshold Evidence",
        "The selected candidate is the lowest value meeting the desired median warning time; otherwise it is the best available lead time.",
        9,
    )
    warning_headers = [
        f"Planning candidate ({unit})",
        f"Cleaning candidate ({unit})",
        "Qualifying cycles",
        "Median warning (h)",
        "Cycles ≥1 h",
        "Cycles ≥2 h",
        "No advance warning",
        "Meets target?",
        "Selected?",
    ]
    _header(warning_headers, warning_ws, 4)
    warning_end = max(4 + len(warning_candidates), 5)
    timing_start = 5
    timing_end = max(timing_last, 5)
    timing_warning = f"{_safe_formula_sheet('Timing Detail')}!$A${timing_start}:$A${timing_end}"
    timing_clean = f"{_safe_formula_sheet('Timing Detail')}!$B${timing_start}:$B${timing_end}"
    timing_lead = f"{_safe_formula_sheet('Timing Detail')}!$H${timing_start}:$H${timing_end}"
    warning_target_ref = f"{_safe_formula_sheet('Configuration')}!$B${config_cells['Desired warning time']}"
    for candidate_index, candidate in enumerate(warning_candidates):
        row_number = 5 + candidate_index
        warning_ws.cell(row_number, 1, _number(candidate["warning_threshold"]))
        warning_ws.cell(row_number, 2, _number(candidate["clean_threshold"]))
        warning_ws.cell(
            row_number,
            3,
            f'=COUNTIFS({timing_warning},A{row_number},{timing_clean},B{row_number},{timing_lead},">="&0)',
        )
        warning_ws.cell(
            row_number,
            4,
            (
                f'=IFERROR(AVERAGE('
                f'SUMIFS({_safe_formula_sheet("Timing Detail")}!$H$5:$H${timing_end},'
                f'{_safe_formula_sheet("Timing Detail")}!$A$5:$A${timing_end},A{row_number},'
                f'{_safe_formula_sheet("Timing Detail")}!$B$5:$B${timing_end},B{row_number},'
                f'{_safe_formula_sheet("Timing Detail")}!$K$5:$K${timing_end},INT((C{row_number}+1)/2)),'
                f'SUMIFS({_safe_formula_sheet("Timing Detail")}!$H$5:$H${timing_end},'
                f'{_safe_formula_sheet("Timing Detail")}!$A$5:$A${timing_end},A{row_number},'
                f'{_safe_formula_sheet("Timing Detail")}!$B$5:$B${timing_end},B{row_number},'
                f'{_safe_formula_sheet("Timing Detail")}!$K$5:$K${timing_end},INT((C{row_number}+2)/2))),"")'
            ),
        )
        warning_ws.cell(
            row_number,
            5,
            f'=COUNTIFS({timing_warning},A{row_number},{timing_clean},B{row_number},{timing_lead},">="&1)',
        )
        warning_ws.cell(
            row_number,
            6,
            f'=COUNTIFS({timing_warning},A{row_number},{timing_clean},B{row_number},{timing_lead},">="&2)',
        )
        warning_ws.cell(
            row_number,
            7,
            f'=COUNTIFS({timing_warning},A{row_number},{timing_clean},B{row_number},{timing_lead},0)',
        )
        warning_ws.cell(row_number, 8, f'=AND(ISNUMBER(D{row_number}),D{row_number}>={warning_target_ref})')
        warning_ws.cell(
            row_number,
            9,
            (
                f'=IF(COUNTIF($H$5:$H${warning_end},TRUE)>0,'
                f'AND(H{row_number},COUNTIF($H$5:H{row_number},TRUE)=1),'
                f'AND(ISNUMBER(D{row_number}),D{row_number}=MAX($D$5:$D${warning_end})))'
            ),
        )
        _formula_row_fill(warning_ws, row_number, 3, 9)
    warning_ws.freeze_panes = "A5"
    warning_ws.auto_filter.ref = f"A4:I{warning_end}"
    _fit_columns(warning_ws, {1: 23, 2: 23, 3: 18, 4: 21, 5: 17, 6: 17, 7: 21, 8: 17, 9: 17})

    _title(
        degradation_ws,
        "Cycle Degradation",
        "Positive degradation rate means temperature change declined; negative means it improved during the cycle.",
        10,
    )
    degradation_columns = [
        ("cycle_id", "Cycle ID"),
        ("cycle_start", "Cycle start"),
        ("cycle_end", "Cycle end"),
        ("comparable_samples", "Comparable samples"),
        ("first_temperature_change", f"First change ({unit})"),
        ("last_temperature_change", f"Last change ({unit})"),
        ("temperature_change_slope_per_day", f"Signed slope ({unit}/day)"),
        ("degradation_rate_per_day", f"Degradation rate ({unit}/day)"),
        ("net_temperature_change", f"Net change ({unit})"),
        ("wash_after_cycle", "Wash after cycle"),
    ]
    degradation_last = _write_dict_rows(
        degradation_ws, 4, degradation_rows, degradation_columns
    )
    degradation_ws.freeze_panes = "D5"
    degradation_ws.auto_filter.ref = f"A4:J{degradation_last}"
    for row in range(5, degradation_last + 1):
        for column in (2, 3):
            degradation_ws.cell(row, column).number_format = "yyyy-mm-dd hh:mm:ss"
        for column in range(5, 10):
            degradation_ws.cell(row, column).number_format = "0.000"
    _fit_columns(degradation_ws, {1: 11, 2: 24, 3: 24, 4: 20}, 22)

    _title(
        quality_ws,
        "Data Quality and Exclusions",
        "Counts are not mutually exclusive. Every excluded timestamp remains available in Exclusions and Calculations.",
        4,
    )
    quality_columns = [
        ("check", "Check"),
        ("rows", "Rows"),
        ("percent_of_rows", "Share of rows"),
    ]
    quality_last = _write_dict_rows(quality_ws, 4, data_quality_rows, quality_columns)
    for row in range(5, quality_last + 1):
        quality_ws.cell(row, 3).number_format = "0.0%"
        if isinstance(quality_ws.cell(row, 3).value, (int, float)):
            quality_ws.cell(row, 3).value /= 100
    quality_ws.freeze_panes = "A5"
    quality_ws.auto_filter.ref = f"A4:C{quality_last}"
    _fit_columns(quality_ws, {1: 50, 2: 18, 3: 20, 4: 20})

    _title(
        exclusions_ws,
        "Excluded Timestamp Detail",
        "No excluded row is silently removed. Reasons may contain more than one semicolon-separated rule.",
        5,
    )
    _header(
        ["Timestamp", "Invalid reason", f"Side 1 temperature change ({unit})", "Flow 1", "Wash event ID"],
        exclusions_ws,
        4,
    )
    for row in exclusions:
        exclusions_ws.append(row)
    exclusions_last = 4 + len(exclusions)
    exclusions_ws.freeze_panes = "A5"
    exclusions_ws.auto_filter.ref = f"A4:E{exclusions_last}"
    for row in range(5, exclusions_last + 1):
        exclusions_ws.cell(row, 1).number_format = "yyyy-mm-dd hh:mm:ss"
    _fit_columns(exclusions_ws, {1: 24, 2: 55, 3: 25, 4: 18, 5: 16})

    # Summary formula model and reconciliation.
    _title(
        summary_ws,
        f"{metadata['asset_id']} — {metadata['study_name']}",
        "Engineer-facing conclusion, supporting statistics, and Python-versus-Excel reconciliation.",
        8,
    )
    summary_ws["A4"] = "ENGINEERING-REVIEW CANDIDATES"
    summary_ws["A4"].font = Font(name="Segoe UI", size=12, bold=True, color=TEAL)
    summary_ws.merge_cells("A4:H4")
    _header(["Metric", "Excel formula result", "Python result", "Difference / check"], summary_ws, 6)
    clean_excel = (
        f'=IFERROR(INDEX({_safe_formula_sheet("Threshold Evidence")}!$A$5:$A${candidate_end},'
        f'MATCH(TRUE,{_safe_formula_sheet("Threshold Evidence")}!$N$5:$N${candidate_end},0)),"")'
    )
    warning_excel = (
        f'=IFERROR(INDEX({_safe_formula_sheet("Warning Evidence")}!$A$5:$A${warning_end},'
        f'MATCH(TRUE,{_safe_formula_sheet("Warning Evidence")}!$I$5:$I${warning_end},0)),"")'
    )
    median_excel = (
        f'=IFERROR(INDEX({_safe_formula_sheet("Warning Evidence")}!$D$5:$D${warning_end},'
        f'MATCH(TRUE,{_safe_formula_sheet("Warning Evidence")}!$I$5:$I${warning_end},0)),"")'
    )
    summary_metrics = [
        ("Full wash activations", f"=SUM({_safe_formula_sheet('Wash Events')}!$F$5:$F${wash_last})", summary["full_washes"]),
        (f"Cleaning candidate ({unit})", clean_excel, summary.get("selected_clean_threshold")),
        (f"Planning candidate ({unit})", warning_excel, summary.get("selected_warning_threshold")),
        ("Median warning time (hours)", median_excel, summary.get("median_warning_lead_hours")),
    ]
    for row_number, (label, formula, python_value) in enumerate(summary_metrics, start=7):
        summary_ws.cell(row_number, 1, label)
        summary_ws.cell(row_number, 2, formula)
        summary_ws.cell(row_number, 3, python_value)
        summary_ws.cell(
            row_number,
            4,
            f'=IF(AND(ISNUMBER(B{row_number}),ISNUMBER(C{row_number})),IF(ABS(B{row_number}-C{row_number})<0.0001,"PASS","CHECK"),"CHECK")',
        )
        for column in (2, 4):
            summary_ws.cell(row_number, column).fill = PatternFill("solid", fgColor=FORMULA_GREEN)
    summary_ws["A12"] = (
        "The workbook formulas recalculate row-level temperature change, wash classification, "
        "cleaning-candidate evidence, planning lead time, and the displayed recommendation. "
        "Python remains responsible for exact timestamp alignment and operating-cycle boundaries."
    )
    summary_ws.merge_cells("A12:H13")
    summary_ws["A12"].alignment = Alignment(wrap_text=True, vertical="top")
    summary_ws["A12"].fill = PatternFill("solid", fgColor=PALE_TEAL)

    _section(summary_ws, 15, "Wash recovery statistics", 8)
    _header(["Statistic", f"Temperature recovery ({unit})"], summary_ws, 16)
    wash_recovery_range = f"{_safe_formula_sheet('Wash Results')}!$H$5:$H${recovery_last}"
    stats = [
        ("Comparable washes", f"=COUNT({wash_recovery_range})"),
        ("Average recovery", f"=IFERROR(AVERAGE({wash_recovery_range}),\"\")"),
        ("Median recovery", f"=IFERROR(MEDIAN({wash_recovery_range}),\"\")"),
        ("Minimum recovery", f"=IFERROR(MIN({wash_recovery_range}),\"\")"),
        ("Maximum recovery", f"=IFERROR(MAX({wash_recovery_range}),\"\")"),
    ]
    for row_number, (label, formula) in enumerate(stats, start=17):
        summary_ws.cell(row_number, 1, label)
        summary_ws.cell(row_number, 2, formula)
        summary_ws.cell(row_number, 2).fill = PatternFill("solid", fgColor=FORMULA_GREEN)

    _section(summary_ws, 23, "Temperature degradation statistics", 8)
    _header(["Statistic", f"Degradation rate ({unit}/day)"], summary_ws, 24)
    deg_range = f"{_safe_formula_sheet('Cycle Degradation')}!$H$5:$H${max(degradation_last, 5)}"
    deg_stats = [
        ("Cycles with a calculated rate", f"=COUNT({deg_range})"),
        ("Average degradation rate", f"=IFERROR(AVERAGE({deg_range}),\"\")"),
        ("Median degradation rate", f"=IFERROR(MEDIAN({deg_range}),\"\")"),
        ("Minimum degradation rate", f"=IFERROR(MIN({deg_range}),\"\")"),
        ("Maximum degradation rate", f"=IFERROR(MAX({deg_range}),\"\")"),
    ]
    for row_number, (label, formula) in enumerate(deg_stats, start=25):
        summary_ws.cell(row_number, 1, label)
        summary_ws.cell(row_number, 2, formula)
        summary_ws.cell(row_number, 2).fill = PatternFill("solid", fgColor=FORMULA_GREEN)

    _section(summary_ws, 31, "How the recommendation was made", 8)
    explanation = (
        "Cleaning candidates are tested across the configured range. A candidate must have the "
        "configured minimum number of comparable washes both below and at/above it. The selected "
        "cleaning candidate maximizes useful-recovery success, then median-recovery separation, "
        "then evidence count. Planning candidates are evaluated from the cleaning candidate upward; "
        "the lowest candidate meeting the desired median warning time is selected."
    )
    summary_ws["A32"] = explanation
    summary_ws.merge_cells("A32:H35")
    summary_ws["A32"].alignment = Alignment(wrap_text=True, vertical="top")
    summary_ws["A32"].fill = PatternFill("solid", fgColor=PALE_AMBER)
    summary_ws["A37"] = (
        "These values are engineering-review candidates, not approved operating limits. "
        "Review individual washes, exclusions, product/quality context, instruments, and maintenance history."
    )
    summary_ws.merge_cells("A37:H39")
    summary_ws["A37"].alignment = Alignment(wrap_text=True, vertical="top")
    summary_ws["A37"].fill = PatternFill("solid", fgColor=PALE_RED)
    _fit_columns(summary_ws, {1: 36, 2: 30, 3: 20, 4: 20, 5: 16, 6: 16, 7: 16, 8: 16})
    summary_ws.freeze_panes = "A6"

    for ws in workbook.worksheets:
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.sheet_view.zoomScale = 90

    destination.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(destination)
    workbook.close()
    return destination


def verify_event_study_workbook(path: Path) -> dict[str, Any]:
    """Compact structural/formula verification used by tests and handoff checks."""

    workbook = load_workbook(path, read_only=False, data_only=False)
    try:
        expected_sheets = [
            "Summary",
            "Configuration",
            "Tag Dictionary",
            "Raw Data",
            "Calculations",
            "Wash Events",
            "Wash Results",
            "Threshold Detail",
            "Threshold Evidence",
            "Warning Evidence",
            "Timing Detail",
            "Cycle Degradation",
            "Data Quality",
            "Exclusions",
        ]
        if workbook.sheetnames != expected_sheets:
            raise ValueError(f"Unexpected sheets: {workbook.sheetnames}")
        formulas = 0
        formula_errors: list[str] = []
        for ws in workbook.worksheets:
            for row in ws.iter_rows():
                for cell in row:
                    if isinstance(cell.value, str) and cell.value.startswith("="):
                        formulas += 1
                        if any(
                            token in cell.value
                            for token in ("#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A")
                        ):
                            formula_errors.append(f"{ws.title}!{cell.coordinate}")
        if not formulas:
            raise ValueError("Workbook contains no formulas.")
        if formula_errors:
            raise ValueError(f"Formula errors found in {formula_errors[:10]}")
        return {
            "sheets": workbook.sheetnames,
            "formula_cells": formulas,
            "raw_rows": workbook["Raw Data"].max_row - 4,
            "wash_rows": workbook["Wash Results"].max_row - 4,
        }
    finally:
        workbook.close()
