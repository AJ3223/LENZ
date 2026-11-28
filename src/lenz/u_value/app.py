from __future__ import annotations

import copy
import csv
from dataclasses import replace
import json
import math
import threading
from datetime import datetime, timedelta
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, Callable, Mapping, Sequence

import matplotlib.dates as mdates
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure

from lenz.app import (
    APP_BASE,
    DND_TEXT,
    DRAG_DROP_AVAILABLE,
    DateTimeDialog,
    parse_datetime,
    recent_time_range,
)
from lenz.chart_interaction import HOVER_HELP, MatplotlibValueInspector
from lenz.config import (
    FETCH_BATCH_SIZE,
    MAX_CONDITIONS,
    SOURCES,
    user_config_path,
)
from lenz.database import (
    ALLOWED_OPERATORS,
    HistorianRepository,
    QueryCancelledError,
    filter_history_rows_by_conditions,
)
from lenz.models import (
    Condition,
    QueryRequest,
    TagIdentity,
    historian_map_is_numeric,
)
from lenz.session_config import safe_session_filename
from lenz.trend_controls import (
    DEFAULT_TREND_INTERVAL_SECONDS,
    build_trend_interval_selector,
    rolling_average_points,
    split_trend_segments,
    trend_interval_label,
    trend_interval_seconds,
)
from lenz.plotting import (
    CHART_MODE_SEPARATE,
    ExcelPlotOptions,
    PlotDialog,
    PythonPlotOptions,
)
from lenz.ui_layout import (
    NO_SAVED_CONFIG_LABEL,
    ScrollablePage,
    apply_lenz_windows_identity,
    build_workspace_header,
    configure_lenz_theme,
    is_no_saved_config,
    saved_config_selector_values,
    set_preferred_window_size,
)

from .audit import EquipmentAuditLog, configuration_changes
from .calculation import (
    DutyReconciliationSummary,
    UValueSample,
    UValueSummary,
    calculate_series,
    summarize_duty_reconciliation,
    summarize_samples,
)
from .catalog import (
    CatalogStore,
    binding_identity,
    equipment_identities,
    equipment_readiness,
    load_fluid_profiles,
)
from .config_values import (
    canonicalize_equipment_config,
    trim_equipment_number,
)
from .learning import (
    DATE_PRECISION_DATE_ONLY,
    DATE_PRECISION_EXACT_TIME,
    LearningStore,
    candidate_eligibility,
    condition_signature,
    conditions_from_payload,
    evidence_fingerprint,
    evidence_statistics,
    event_date_precision,
)
from .workbook_import import (
    EquipmentWorkbookError,
    ImportIssue,
    SheetImportResult,
    WorkbookImportResult,
    read_equipment_workbook,
    save_equipment_template,
    validate_imported_equipment,
)
from .flow import side_flow_configuration


TAG_ROLES = (
    "hot_flow",
    "hot_temp_in",
    "hot_temp_out",
    "cold_flow",
    "cold_temp_in",
    "cold_temp_out",
    "hot_glycerine_pct",
    "cold_glycerine_pct",
)
CP_MODE_LABELS = {
    "Fixed Cp": "fixed",
    "Glycerine / water": "glycerine_water",
}
CP_MODE_NAMES = {value: key for key, value in CP_MODE_LABELS.items()}
PERCENT_SOURCE_LABELS = {"Fixed %": "fixed", "Historian tag": "tag"}
PERCENT_SOURCE_NAMES = {
    value: key for key, value in PERCENT_SOURCE_LABELS.items()
}
FLOW_UNIT_LABELS = {"lb/hr": "lb_per_hr", "GPM": "gpm"}
FLOW_UNIT_NAMES = {value: key for key, value in FLOW_UNIT_LABELS.items()}
DUTY_LABELS = {
    "Auto (average available sides)": "auto",
    "Hot side only": "hot",
    "Cold side only": "cold",
}
DUTY_NAMES = {value: key for key, value in DUTY_LABELS.items()}
U_VALUE_CONFIG_FORMAT = "lenz-u-value-analysis"
U_VALUE_CONFIG_VERSION = 2
_INITIAL_SAVED_U_VALUE_CONFIG_DIR = user_config_path("saved_u_value_configs")
SAVED_U_VALUE_CONFIG_DIR = _INITIAL_SAVED_U_VALUE_CONFIG_DIR
U_VALUE_IMPORT_TEMPLATE_NAME = "LENZ_U_Value_Import_Template.xlsx"

def current_saved_u_value_config_dir() -> Path:
    """Resolve the QA/user override at use time while keeping test overrides."""

    if SAVED_U_VALUE_CONFIG_DIR != _INITIAL_SAVED_U_VALUE_CONFIG_DIR:
        return SAVED_U_VALUE_CONFIG_DIR
    return user_config_path("saved_u_value_configs")


def _number(value: str, label: str, *, optional: bool = False) -> float | None:
    cleaned = value.strip()
    if not cleaned and optional:
        return None
    try:
        number = float(cleaned)
    except ValueError as exc:
        raise ValueError(f"{label} must be a number.") from exc
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite.")
    return trim_equipment_number(number)


def _fmt(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value:,.{digits}f}"


EQUIPMENT_FIELD_LABELS = {
    "service": "Service / description",
    "setup_notes": "Setup notes",
    "area_ft2": "Area (ft²)",
    "clean_u": "Default Clean U",
    "dirty_u": "Default Dirty U",
    "correction_factor": "LMTD correction factor",
    "spec_mtd_correction.enabled": "Use spec-sheet MTD correction",
    "spec_mtd_correction.spec_mtd_f": "Spec-sheet MTD / corrected LMTD (°F)",
    "flow_scale_to_lb_per_hr": "Mass-flow multiplier (lb/hr sides)",
    "duty_method": "Duty source",
    "normalization.enabled": "Flow normalization enabled",
    "normalization.exponent": "Flow exponent",
    "normalization.reference_hot_flow": "Reference hot mass flow (lb/hr)",
    "normalization.reference_cold_flow": "Reference cold mass flow (lb/hr)",
    "hot.cp.mode": "Hot-side Cp method",
    "hot.cp.value": "Hot-side fixed Cp",
    "hot.cp.glycerine_percent_source": "Hot-side glycerine % source",
    "hot.cp.glycerine_percent": "Hot-side fixed glycerine %",
    "hot.cp.glycerine_percent_tag_role": "Hot-side composition tag role",
    "hot.flow.unit": "Hot-side flow unit",
    "hot.flow.density_lb_per_gal": "Hot-side density (lb/gal)",
    "cold.cp.mode": "Cold-side Cp method",
    "cold.cp.value": "Cold-side fixed Cp",
    "cold.cp.glycerine_percent_source": "Cold-side glycerine % source",
    "cold.cp.glycerine_percent": "Cold-side fixed glycerine %",
    "cold.cp.glycerine_percent_tag_role": "Cold-side composition tag role",
    "cold.flow.unit": "Cold-side flow unit",
    "cold.flow.density_lb_per_gal": "Cold-side density (lb/gal)",
}


def _equipment_field_label(field: str) -> str:
    if field in EQUIPMENT_FIELD_LABELS:
        return EQUIPMENT_FIELD_LABELS[field]
    parts = field.split(".")
    if len(parts) == 3 and parts[0] == "tags":
        role = parts[1].replace("_", " ").title()
        suffix = {
            "tag": "Aspen tag",
            "server": "Aspen server",
            "map": "Aspen map",
        }.get(parts[2], parts[2].replace("_", " ").title())
        return f"{role} — {suffix}"
    return field.replace(".", " › ").replace("_", " ").title()


def _equipment_change_value(value: Any) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (Mapping, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _equipment_change_summary(
    changes: Sequence[Mapping[str, Any]],
) -> str:
    return "\n".join(
        (
            f"• {_equipment_field_label(str(change.get('field', '')))}: "
            f"{_equipment_change_value(change.get('before'))} → "
            f"{_equipment_change_value(change.get('after'))}"
        )
        for change in changes
    )


def read_u_value_rows(
    repository: HistorianRepository,
    request: QueryRequest,
    *,
    progress_callback: Callable[[int, int], None] | None = None,
) -> list[tuple[object, ...]]:
    """Read live U inputs directly and apply same-time conditions in memory."""
    repository.validate(request)
    if repository.is_live:
        from lenz.live_ip21 import iter_history

        identities: list[TagIdentity] = []
        seen: set[tuple[str, str, str]] = set()
        for identity in (
            *request.selected_tags,
            *(condition.identity for condition in request.conditions),
        ):
            if identity.key not in seen:
                identities.append(identity)
                seen.add(identity.key)
        rows: list[tuple[object, ...]] = []
        for row in iter_history(
            identities,
            request.start,
            request.end,
            sample_seconds=request.sample_seconds,
            progress_callback=progress_callback,
        ):
            repository.check_cancelled()
            rows.append(row)
        repository.check_cancelled()
        filtered = filter_history_rows_by_conditions(
            rows,
            selected_tags=request.selected_tags,
            conditions=request.conditions,
            condition_match_mode=request.condition_match_mode,
        )
        repository.check_cancelled()
        return filtered
    rows: list[tuple[object, ...]] = []
    with repository.stream(request) as cursor:
        while batch := cursor.fetchmany(FETCH_BATCH_SIZE):
            rows.extend(batch)
    return rows


def _build_u_value_query_request(
    equipment: Mapping[str, Any],
    conditions: Sequence[Condition],
    *,
    start: datetime,
    end: datetime,
    sample_seconds: int,
) -> QueryRequest:
    """Build an analysis request without treating conditions as output tags."""
    selected = equipment_identities(equipment)
    if not selected:
        raise ValueError("No usable historian mappings are configured.")
    return QueryRequest(
        selected_tags=selected,
        conditions=tuple(conditions),
        start=start,
        end=end,
        sample_seconds=sample_seconds,
    )


def u_value_config_payload(
    equipment_id: str,
    start_text: str,
    end_text: str,
    clean_date_text: str,
    conditions: Sequence[Condition],
    *,
    name: str = "",
    learning_profile_id: str = "",
    cleaning_event_id: str = "",
    sample_seconds: int = DEFAULT_TREND_INTERVAL_SECONDS,
) -> dict[str, Any]:
    payload = {
        "format": U_VALUE_CONFIG_FORMAT,
        "version": U_VALUE_CONFIG_VERSION,
        "equipment_id": equipment_id.strip(),
        "analysis_window": {
            "start": start_text.strip(),
            "end": end_text.strip(),
            "cleaning_date": clean_date_text.strip(),
        },
        "sample_seconds": trend_interval_seconds(sample_seconds),
        "conditions": [
            {
                "tag": condition.identity.tag,
                "server": condition.identity.server,
                "map": condition.identity.map_name,
                "operator": condition.operator,
                "value": condition.value,
            }
            for condition in conditions
        ],
        "learning": {
            "profile_id": learning_profile_id,
            "cleaning_event_id": cleaning_event_id,
        },
    }
    if name.strip():
        payload["name"] = name.strip()
    return payload


def u_value_config_display_name(path: Path) -> str:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        name = str(payload.get("name", "")).strip()
    except (OSError, ValueError, TypeError, AttributeError):
        name = ""
    return name or path.stem


def u_value_config_equipment_id(path: Path) -> str:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, Mapping):
            return ""
        return str(payload.get("equipment_id") or "").strip()
    except (OSError, ValueError, TypeError, AttributeError):
        return ""


def u_value_config_filename(equipment_id: str, name: str) -> str:
    equipment_stem = Path(safe_session_filename(equipment_id)).stem
    return f"{equipment_stem}__{safe_session_filename(name)}"


def list_u_value_configs(
    directory: Path | None = None,
    *,
    equipment_id: str | None = None,
) -> dict[str, Path]:
    directory = directory or current_saved_u_value_config_dir()
    if not directory.exists():
        return {}
    equipment_key = (equipment_id or "").strip().casefold()
    result: dict[str, Path] = {}
    for path in sorted(directory.glob("*.json"), key=lambda item: item.name.casefold()):
        if equipment_key and u_value_config_equipment_id(path).casefold() != equipment_key:
            continue
        label = u_value_config_display_name(path)
        if label in result:
            label = f"{label} ({path.stem})"
        result[label] = path
    return result


def parse_u_value_config(
    payload: object,
) -> tuple[str, str, str, str, tuple[Condition, ...]]:
    if not isinstance(payload, Mapping):
        raise ValueError("The U-value configuration must be a JSON object.")
    if payload.get("format") != U_VALUE_CONFIG_FORMAT:
        raise ValueError("This is not a LENZ U-value configuration.")
    if payload.get("version") not in {1, U_VALUE_CONFIG_VERSION}:
        raise ValueError("This U-value configuration version is not supported.")
    equipment_id = str(payload.get("equipment_id") or "").strip()
    if not equipment_id:
        raise ValueError("The saved configuration has no exchanger ID.")
    window = payload.get("analysis_window")
    if not isinstance(window, Mapping):
        raise ValueError("The saved configuration has no analysis window.")
    start_text = str(window.get("start") or "").strip()
    end_text = str(window.get("end") or "").strip()
    clean_date_text = str(window.get("cleaning_date") or "").strip()
    start = parse_datetime(start_text)
    end = parse_datetime(end_text, end_of_day=True)
    if end < start:
        raise ValueError("The saved start date must be before the end date.")
    if clean_date_text:
        parse_datetime(clean_date_text)
    trend_interval_seconds(
        payload.get("sample_seconds", DEFAULT_TREND_INTERVAL_SECONDS)
    )

    raw_conditions = payload.get("conditions", ())
    if not isinstance(raw_conditions, list):
        raise ValueError("Saved conditions must be a list.")
    if len(raw_conditions) > MAX_CONDITIONS:
        raise ValueError(
            f"The saved configuration exceeds the {MAX_CONDITIONS}-condition limit."
        )
    conditions: list[Condition] = []
    for index, raw in enumerate(raw_conditions, start=1):
        if not isinstance(raw, Mapping):
            raise ValueError(f"Saved condition {index} is invalid.")
        tag = str(raw.get("tag") or "").strip()
        server = str(raw.get("server") or "").strip()
        map_name = str(raw.get("map") or "").strip()
        operator = str(raw.get("operator") or "").strip()
        if not all((tag, server, map_name)):
            raise ValueError(f"Saved condition {index} has an incomplete tag identity.")
        if not historian_map_is_numeric(map_name):
            raise ValueError(f"Saved condition {index} does not use a numeric map.")
        if operator not in ALLOWED_OPERATORS:
            raise ValueError(f"Saved condition {index} has an invalid operator.")
        try:
            value = float(raw.get("value"))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Saved condition {index} has an invalid value.") from exc
        if not math.isfinite(value):
            raise ValueError(f"Saved condition {index} has a non-finite value.")
        conditions.append(
            Condition(
                TagIdentity(
                    tag=tag,
                    server=server,
                    map_name=map_name,
                ),
                operator,
                value,
            )
        )
    return (
        equipment_id,
        start_text,
        end_text,
        clean_date_text,
        tuple(conditions),
    )


def matching_condition_tags(
    text: str,
    tags: Sequence[TagIdentity],
    *,
    server: str = "",
    map_name: str = "",
    limit: int = 50,
) -> tuple[TagIdentity, ...]:
    """Return predictable type-ahead matches, with tag-name matches first."""
    needle = text.strip().casefold()
    server_key = server.strip().casefold()
    map_key = map_name.strip().casefold()
    ranked: list[tuple[int, str, str, str, TagIdentity]] = []
    seen: set[tuple[str, str, str]] = set()
    for identity in tags:
        folded_key = tuple(part.casefold() for part in identity.key)
        if folded_key in seen or not identity.numeric:
            continue
        if server_key and identity.server.casefold() != server_key:
            continue
        if map_key and identity.map_name.casefold() != map_key:
            continue
        seen.add(folded_key)
        tag = identity.tag.casefold()
        description = identity.description.casefold()
        area = identity.area.casefold()
        if not needle:
            rank = 0
        elif tag.startswith(needle):
            rank = 0
        elif any(part.startswith(needle) for part in tag.replace("-", " ").split()):
            rank = 1
        elif needle in tag:
            rank = 2
        elif needle in description or needle in area:
            rank = 3
        else:
            continue
        ranked.append(
            (
                rank,
                identity.tag.casefold(),
                identity.server.casefold(),
                identity.map_name.casefold(),
                identity,
            )
        )
    ranked.sort(key=lambda item: item[:4])
    return tuple(item[-1] for item in ranked[: max(0, limit)])


class EquipmentChangeConfirmationDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Misc,
        *,
        title: str,
        prompt: str,
        changes: Sequence[Mapping[str, Any]] = (),
        note: str = "",
    ) -> None:
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title(title)
        self.transient(parent)
        self.grab_set()
        self.result = False
        self.minsize(620, 360)
        set_preferred_window_size(self, 820, 580 if changes else 430)

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        row = 0
        ttk.Label(
            body,
            text=prompt,
            style="PL.Subtitle.TLabel",
            wraplength=760,
            justify="left",
        ).grid(row=row, column=0, sticky="ew", pady=(0, 8))
        row += 1

        self.changes_text: tk.Text | None = None
        if changes:
            ttk.Label(
                body,
                text=f"Review all {len(changes)} field changes",
                style="U.Metric.TLabel",
            ).grid(row=row, column=0, sticky="w", pady=(2, 5))
            row += 1
            changes_frame = ttk.Frame(body)
            changes_frame.grid(row=row, column=0, sticky="nsew")
            changes_frame.columnconfigure(0, weight=1)
            changes_frame.rowconfigure(0, weight=1)
            body.rowconfigure(row, weight=1)
            self.changes_text = tk.Text(
                changes_frame,
                wrap="word",
                height=14,
                font=("Consolas", 9),
                padx=8,
                pady=8,
            )
            self.changes_text.grid(row=0, column=0, sticky="nsew")
            changes_scroll = ttk.Scrollbar(
                changes_frame,
                orient="vertical",
                command=self.changes_text.yview,
            )
            changes_scroll.grid(row=0, column=1, sticky="ns")
            self.changes_text.configure(yscrollcommand=changes_scroll.set)
            self.changes_text.insert("1.0", _equipment_change_summary(changes))
            self.changes_text.configure(state="disabled")
            row += 1

        if note:
            ttk.Label(
                body,
                text=note,
                style="U.Muted.TLabel",
                wraplength=760,
                justify="left",
            ).grid(row=row, column=0, sticky="ew", pady=(9, 0))
            row += 1
        ttk.Label(
            body,
            text="This action will be recorded in the change log.",
            style="U.Muted.TLabel",
        ).grid(row=row, column=0, sticky="w", pady=(9, 0))
        row += 1

        buttons = ttk.Frame(body)
        buttons.grid(row=row, column=0, sticky="e", pady=(12, 0))
        cancel_button = ttk.Button(buttons, text="Cancel", command=self.destroy)
        cancel_button.pack(side="left")
        ttk.Button(buttons, text="Continue", command=self._accept).pack(
            side="left",
            padx=(8, 0),
        )
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", lambda _event: self.destroy())
        cancel_button.focus_set()

    def _accept(self) -> None:
        self.result = True
        self.destroy()


class ConditionDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Misc,
        tags: Sequence[TagIdentity] = (),
        *,
        preferred_tags: Sequence[TagIdentity] = (),
        initial: TagIdentity | None = None,
        initial_conditions: Sequence[Condition] = (),
        max_conditions: int = MAX_CONDITIONS,
    ) -> None:
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Add run condition")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: tuple[Condition, ...] | None = None
        self.max_conditions = max(1, max_conditions)
        preferred: list[TagIdentity] = []
        preferred_keys: set[tuple[str, str, str]] = set()
        for identity in preferred_tags:
            key = tuple(part.strip().casefold() for part in identity.key)
            if identity.numeric and key not in preferred_keys:
                preferred.append(identity)
                preferred_keys.add(key)
        all_tags = (*preferred, *tags)
        self.tags = matching_condition_tags(
            "",
            all_tags,
            limit=max(50, len(all_tags)),
        )
        available_keys = {
            tuple(part.strip().casefold() for part in identity.key)
            for identity in self.tags
        }
        self.preferred_tags = tuple(
            identity
            for identity in preferred
            if tuple(part.strip().casefold() for part in identity.key)
            in available_keys
        )
        self.filtered_tags: tuple[TagIdentity, ...] = ()
        self._display_index: dict[str, TagIdentity] = {}
        self.tag_var = tk.StringVar()
        self.server_var = tk.StringVar(value="ExampleHistorian")
        self.map_var = tk.StringVar(value="IP_ANALOGMAP")
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        ttk.Label(body, text="Historian tag").grid(
            row=0, column=0, sticky="w", pady=3
        )
        tag_controls = ttk.Frame(body)
        tag_controls.grid(row=0, column=1, sticky="ew", pady=3)
        tag_controls.columnconfigure(0, weight=1)
        self.tag_combo = ttk.Combobox(
            tag_controls,
            textvariable=self.tag_var,
            width=34,
        )
        self.tag_combo.grid(row=0, column=0, sticky="ew")
        self._suggestion_post_after_id: str | None = None
        self._suggestion_popdown = ""
        self._suggestion_listbox = ""
        self._suggestion_keyboard_index: int | None = None
        self._prepare_suggestion_popup()
        self.paste_tag_button = ttk.Button(
            tag_controls,
            text="Paste",
            command=self._paste_tag,
        )
        self.paste_tag_button.grid(row=0, column=1, padx=(6, 0))
        self.tag_combo.bind("<KeyRelease>", self._on_tag_typing)
        self.tag_combo.bind("<<ComboboxSelected>>", self._suggestion_selected)
        self.tag_combo.bind("<Down>", self._suggestion_down)
        self.tag_combo.bind("<Up>", self._suggestion_up)
        self.tag_combo.bind("<Return>", self._accept_keyboard_suggestion)
        self.tag_combo.bind("<Escape>", self._escape_suggestions)
        self.tag_combo.bind("<Tab>", self._dismiss_suggestions)
        if DRAG_DROP_AVAILABLE:
            self.tag_combo.drop_target_register(DND_TEXT)
            self.tag_combo.dnd_bind("<<Drop>>", self._handle_tag_drop)
        for row, (label, variable) in enumerate(
            (
                ("Server", self.server_var),
                ("Map", self.map_var),
            ),
            start=1,
        ):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", pady=3)
            ttk.Entry(body, textvariable=variable, width=34).grid(
                row=row, column=1, sticky="ew", pady=3
            )
        self.suggestion_var = tk.StringVar()
        ttk.Label(
            body,
            textvariable=self.suggestion_var,
            foreground="#52616d",
        ).grid(row=3, column=1, sticky="w", pady=(0, 4))
        ttk.Label(body, text="Condition").grid(row=4, column=0, sticky="w", pady=3)
        self.conditions_frame = ttk.Frame(body)
        self.conditions_frame.grid(row=4, column=1, sticky="ew", pady=3)
        self.conditions_frame.columnconfigure(2, weight=1)
        self.condition_rows: list[
            tuple[tk.StringVar, tk.StringVar, ttk.Frame]
        ] = []
        self._add_condition_row()
        ttk.Label(
            body,
            text=(
                "Only timestamps satisfying every condition are included. "
                "Drop, paste, or type a tag; the match list filters as you "
                "type and stays open without taking control. Use Up/Down and "
                "Enter, or click a match."
            ),
            wraplength=360,
            foreground="#52616d",
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(8, 10))
        buttons = ttk.Frame(body)
        buttons.grid(row=6, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(
            buttons,
            text="Add condition(s)",
            command=self._accept,
            style="PL.Primary.TButton",
        ).pack(
            side="right", padx=(0, 6)
        )
        self.bind("<Return>", lambda _event: self._accept())
        self.bind("<Escape>", lambda _event: self.destroy())
        self._identity_scope_traces = (
            self.server_var.trace_add("write", self._identity_scope_changed),
            self.map_var.trace_add("write", self._identity_scope_changed),
        )
        self._refresh_suggestions()
        if initial is not None:
            self._select_identity(initial)
        if initial_conditions:
            first = initial_conditions[0]
            self._select_identity(first.identity)
            self.operator_var.set(first.operator)
            self.value_var.set(f"{first.value:g}")
            for saved in initial_conditions[1:self.max_conditions]:
                self._add_condition_row()
                operator_var, value_var, _row = self.condition_rows[-1]
                operator_var.set(saved.operator)
                value_var.set(f"{saved.value:g}")
        self.tag_combo.focus_set()


    def _prepare_suggestion_popup(self) -> None:
        """Keep the native dropdown visible without moving focus into it."""
        try:
            combo_path = str(self.tag_combo)
            popdown = str(
                self.tk.call(
                    "ttk::combobox::PopdownWindow",
                    combo_path,
                )
            )
            listbox = f"{popdown}.f.l"
            self.tk.call(
                "bind",
                listbox,
                "<Map>",
                f"focus -force {combo_path}; break",
            )
        except tk.TclError:
            return
        self._suggestion_popdown = popdown
        self._suggestion_listbox = listbox

    def _add_condition_row(self) -> None:
        if len(self.condition_rows) >= self.max_conditions:
            return
        row_index = len(self.condition_rows)
        operator_var = tk.StringVar(value=">=" if row_index == 0 else "<=")
        value_var = tk.StringVar()
        row = ttk.Frame(self.conditions_frame)
        row.grid(row=row_index, column=0, columnspan=3, sticky="ew", pady=(0, 4))
        row.columnconfigure(2, weight=1)
        ttk.Label(row, text="AND" if row_index else "").grid(
            row=0, column=0, sticky="w", padx=(0, 6)
        )
        ttk.Combobox(
            row,
            textvariable=operator_var,
            values=(">", ">=", "<", "<=", "=", "!="),
            state="readonly",
            width=6,
        ).grid(row=0, column=1, sticky="w")
        ttk.Entry(row, textvariable=value_var, width=20).grid(
            row=0, column=2, sticky="ew", padx=(6, 0)
        )
        if row_index == 0:
            self.add_condition_row_button = ttk.Button(
                row,
                text="+ Add another",
                command=self._add_condition_row,
            )
            self.add_condition_row_button.grid(row=0, column=3, padx=(6, 0))
            self.operator_var = operator_var
            self.value_var = value_var
        else:
            ttk.Button(
                row,
                text="Remove",
                command=lambda target=row: self._remove_condition_row(target),
            ).grid(row=0, column=3, padx=(6, 0))
        self.condition_rows.append((operator_var, value_var, row))
        self._update_add_condition_button()

    def _remove_condition_row(self, target: ttk.Frame) -> None:
        self.condition_rows = [
            item for item in self.condition_rows if item[2] is not target
        ]
        target.destroy()
        for row_index, (_operator, _value, row) in enumerate(self.condition_rows):
            row.grid_configure(row=row_index)
        self._update_add_condition_button()

    def _update_add_condition_button(self) -> None:
        button = getattr(self, "add_condition_row_button", None)
        if button is not None:
            button.configure(
                state=(
                    "disabled"
                    if len(self.condition_rows) >= self.max_conditions
                    else "normal"
                )
            )

    @staticmethod
    def _suggestion_text(identity: TagIdentity) -> str:
        description = f" — {identity.description}" if identity.description else ""
        return f"{identity.display}{description}"

    def _refresh_suggestions(self, *, show_popup: bool = False) -> None:
        typed_text = self.tag_var.get()
        matches = matching_condition_tags(
            typed_text,
            self.tags,
            server=self.server_var.get(),
            map_name=self.map_var.get(),
            limit=max(50, len(self.preferred_tags)),
        )
        if not typed_text.strip() and self.preferred_tags:
            combined: list[TagIdentity] = []
            seen: set[tuple[str, str, str]] = set()
            for identity in (*self.preferred_tags, *matches):
                key = tuple(part.strip().casefold() for part in identity.key)
                if key not in seen:
                    combined.append(identity)
                    seen.add(key)
            self.filtered_tags = tuple(
                combined[: max(50, len(self.preferred_tags))]
            )
        else:
            self.filtered_tags = matches
        displays = tuple(self._suggestion_text(item) for item in self.filtered_tags)
        self._display_index = {
            display.casefold(): identity
            for display, identity in zip(displays, self.filtered_tags)
        }
        self.tag_combo.configure(values=displays)
        count = len(self.filtered_tags)
        if typed_text.strip():
            suggestion = f"{count} matching tag{'s' if count != 1 else ''}"
        elif self.preferred_tags:
            preferred_count = len(self.preferred_tags)
            suggestion = (
                f"{preferred_count} selected tag"
                f"{'s' if preferred_count != 1 else ''} shown first; "
                f"{len(self.tags):,} tags available"
            )
        else:
            suggestion = f"{len(self.tags):,} tags available"
        self.suggestion_var.set(suggestion)
        if show_popup and displays:
            self._schedule_suggestion_popup()
        elif show_popup:
            self._unpost_suggestions()

    def _identity_scope_changed(self, *_args: str) -> None:
        """Refresh tag matches when an engineer edits the identity route."""
        self._suggestion_keyboard_index = None
        self._refresh_suggestions(
            show_popup=self._suggestion_popup_is_open(),
        )

    def _post_suggestions(self) -> None:
        self._suggestion_post_after_id = None
        if not self.winfo_exists() or self.focus_get() is not self.tag_combo:
            return
        if not self.filtered_tags:
            self._unpost_suggestions()
            return
        try:
            caret = self.tag_combo.index("insert")
        except tk.TclError:
            caret = len(self.tag_var.get())
        try:
            self.tk.call("ttk::combobox::Post", str(self.tag_combo))
        except tk.TclError:
            return
        self._apply_suggestion_list_selection()
        try:
            self.tag_combo.focus_force()
            self.tag_combo.icursor(
                min(caret, len(self.tag_var.get()))
            )
        except tk.TclError:
            pass

    def _schedule_suggestion_popup(self) -> None:
        if self._suggestion_post_after_id is not None:
            try:
                self.after_cancel(self._suggestion_post_after_id)
            except tk.TclError:
                pass
        self._suggestion_post_after_id = self.after_idle(
            self._post_suggestions
        )

    def _suggestion_popup_is_open(self) -> bool:
        if not self._suggestion_popdown:
            return False
        try:
            return bool(
                int(
                    self.tk.call(
                        "winfo",
                        "ismapped",
                        self._suggestion_popdown,
                    )
                )
            )
        except (tk.TclError, TypeError, ValueError):
            return False

    def _apply_suggestion_list_selection(self) -> None:
        if not self._suggestion_listbox:
            return
        try:
            self.tk.call(
                self._suggestion_listbox,
                "selection",
                "clear",
                0,
                "end",
            )
            index = self._suggestion_keyboard_index
            if index is None:
                return
            self.tk.call(
                self._suggestion_listbox,
                "selection",
                "set",
                index,
            )
            self.tk.call(
                self._suggestion_listbox,
                "activate",
                index,
            )
            self.tk.call(
                self._suggestion_listbox,
                "see",
                index,
            )
        except tk.TclError:
            pass

    def _move_suggestion(self, direction: int) -> str:
        count = len(self.filtered_tags)
        if not count:
            return "break"
        if not self._suggestion_popup_is_open():
            if self._suggestion_post_after_id is not None:
                try:
                    self.after_cancel(self._suggestion_post_after_id)
                except tk.TclError:
                    pass
                self._suggestion_post_after_id = None
            self._post_suggestions()
        if self._suggestion_keyboard_index is None:
            self._suggestion_keyboard_index = (
                0 if direction > 0 else count - 1
            )
        else:
            self._suggestion_keyboard_index = (
                self._suggestion_keyboard_index + direction
            ) % count
        self._apply_suggestion_list_selection()
        try:
            self.tag_combo.focus_force()
        except tk.TclError:
            pass
        return "break"

    def _suggestion_down(self, _event: tk.Event | None = None) -> str:
        return self._move_suggestion(1)

    def _suggestion_up(self, _event: tk.Event | None = None) -> str:
        return self._move_suggestion(-1)

    def _accept_keyboard_suggestion(
        self,
        _event: tk.Event | None = None,
    ) -> str | None:
        index = self._suggestion_keyboard_index
        if (
            not self._suggestion_popup_is_open()
            or index is None
            or not 0 <= index < len(self.filtered_tags)
        ):
            return None
        self._select_identity(self.filtered_tags[index])
        self._unpost_suggestions()
        try:
            self.tag_combo.focus_force()
            self.tag_combo.icursor("end")
        except tk.TclError:
            pass
        return "break"

    def _escape_suggestions(
        self,
        _event: tk.Event | None = None,
    ) -> str | None:
        if not self._suggestion_popup_is_open():
            return None
        self._unpost_suggestions()
        return "break"

    def _dismiss_suggestions(
        self,
        _event: tk.Event | None = None,
    ) -> None:
        self._unpost_suggestions()

    def _unpost_suggestions(self) -> None:
        if self._suggestion_post_after_id is not None:
            try:
                self.after_cancel(self._suggestion_post_after_id)
            except tk.TclError:
                pass
            self._suggestion_post_after_id = None
        self._suggestion_keyboard_index = None
        try:
            self.tk.call(
                "ttk::combobox::Unpost",
                str(self.tag_combo),
            )
        except tk.TclError:
            pass

    def _on_tag_typing(self, event: tk.Event) -> None:
        if event.keysym in {
            "Up",
            "Down",
            "Left",
            "Right",
            "Return",
            "Escape",
            "Tab",
            "Shift_L",
            "Shift_R",
            "Control_L",
            "Control_R",
        }:
            return
        self._suggestion_keyboard_index = None
        show_popup = bool(self.tag_var.get().strip())
        self._refresh_suggestions(show_popup=show_popup)
        if not show_popup:
            self._unpost_suggestions()

    def _identity_from_text(self, text: str) -> TagIdentity | None:
        cleaned = text.strip().strip("{}").strip()
        displayed = self._display_index.get(cleaned.casefold())
        if displayed is not None:
            return displayed
        fields = [part.strip().strip('"') for part in cleaned.split("\t")]
        if len(fields) >= 3 and all(fields[:3]):
            tag_name, server, map_name = fields[:3]
            exact = [
                item
                for item in self.tags
                if item.tag.casefold() == tag_name.casefold()
                and item.server.casefold() == server.casefold()
                and item.map_name.casefold() == map_name.casefold()
            ]
            if exact:
                return exact[0]
            self.tag_var.set(tag_name)
            self.server_var.set(server)
            self.map_var.set(map_name)
            return None
        matches = [
            item
            for item in self.tags
            if item.tag.casefold() == cleaned.casefold()
        ]
        current_server = self.server_var.get().strip().casefold()
        current_map = self.map_var.get().strip().casefold()
        narrowed = [
            item
            for item in matches
            if item.server.casefold() == current_server
            and item.map_name.casefold() == current_map
        ]
        if len(narrowed) == 1:
            return narrowed[0]
        return matches[0] if len(matches) == 1 else None

    def _select_identity(self, identity: TagIdentity) -> None:
        self.tag_var.set(identity.tag)
        self.server_var.set(identity.server)
        self.map_var.set(identity.map_name)
        self._refresh_suggestions()

    def _suggestion_selected(self, _event: tk.Event | None = None) -> None:
        identity = self._identity_from_text(self.tag_var.get())
        if identity is not None:
            self._select_identity(identity)
        self._suggestion_keyboard_index = None

    def _apply_tag_text(self, text: str) -> None:
        cleaned = str(text or "").replace("\x00", "").strip()
        if not cleaned:
            return
        first_line = cleaned.splitlines()[0].strip()
        self.tag_var.set(first_line)
        identity = self._identity_from_text(first_line)
        if identity is not None:
            self._select_identity(identity)
        else:
            self._refresh_suggestions(show_popup=True)

    def _paste_tag(self) -> None:
        try:
            text = self.clipboard_get()
        except tk.TclError:
            messagebox.showwarning(
                "Run condition",
                "The clipboard does not contain text.",
                parent=self,
            )
            return
        self._apply_tag_text(text)

    def _handle_tag_drop(self, event):
        self._apply_tag_text(event.data)
        self.tag_combo.focus_set()
        return event.action

    def destroy(self) -> None:
        self._unpost_suggestions()
        super().destroy()

    def _accept(self) -> None:
        try:
            identity = self._identity_from_text(self.tag_var.get()) or TagIdentity(
                tag=self.tag_var.get().strip(),
                server=self.server_var.get().strip(),
                map_name=self.map_var.get().strip(),
            )
            if not all(identity.key):
                raise ValueError("Tag, server, and map are required.")
            conditions: list[Condition] = []
            for index, (operator_var, value_var, _row) in enumerate(
                self.condition_rows,
                start=1,
            ):
                value = _number(
                    value_var.get(),
                    f"Condition {index} value",
                )
                conditions.append(
                    Condition(identity, operator_var.get(), float(value))
                )
            self.result = tuple(conditions)
        except ValueError as exc:
            messagebox.showwarning("Run condition", str(exc), parent=self)
            return
        self.destroy()


class NewEquipmentDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("New exchanger")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: tuple[str, str] | None = None
        self.equipment_id_var = tk.StringVar()
        self.service_var = tk.StringVar()

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        ttk.Label(
            body,
            text=(
                "Create an exchanger shell, then complete its calculation "
                "and historian mappings."
            ),
            style="PL.Subtitle.TLabel",
            wraplength=430,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
        ttk.Label(body, text="Equipment ID").grid(row=1, column=0, sticky="w", pady=3)
        equipment_entry = ttk.Entry(
            body,
            textvariable=self.equipment_id_var,
            width=42,
        )
        equipment_entry.grid(row=1, column=1, sticky="ew", padx=(10, 0), pady=3)
        ttk.Label(body, text="Service / description").grid(
            row=2,
            column=0,
            sticky="w",
            pady=3,
        )
        ttk.Entry(body, textvariable=self.service_var, width=42).grid(
            row=2,
            column=1,
            sticky="ew",
            padx=(10, 0),
            pady=3,
        )
        buttons = ttk.Frame(body)
        buttons.grid(row=3, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(
            buttons,
            text="Create exchanger",
            command=self._accept,
            style="PL.Primary.TButton",
        ).pack(side="right", padx=(0, 6))
        self.bind("<Return>", lambda _event: self._accept())
        self.bind("<Escape>", lambda _event: self.destroy())
        equipment_entry.focus_set()

    def _accept(self) -> None:
        equipment_id = self.equipment_id_var.get().strip().upper()
        if not equipment_id:
            messagebox.showwarning(
                "New exchanger",
                "Enter an equipment ID.",
                parent=self,
            )
            return
        self.result = (equipment_id, self.service_var.get().strip())
        self.destroy()


class ImportedEquipmentSetupDialog(tk.Toplevel):
    """Edit one staged workbook sheet using the Equipment Setup fields."""

    def __init__(self, parent: tk.Misc, equipment: Mapping[str, Any]) -> None:
        super().__init__(parent)
        configure_lenz_theme(self)
        self.item = copy.deepcopy(dict(equipment))
        equipment_id = str(self.item.get("id", ""))
        self.title(f"Review imported equipment setup — {equipment_id}")
        self.transient(parent)
        self.minsize(760, 560)
        set_preferred_window_size(self, 900, 700)
        self.grab_set()
        self.result: tuple[dict[str, Any], tuple[ImportIssue, ...]] | None = None

        defaults = self.item.get("_defaults", {})
        if not isinstance(defaults, Mapping):
            defaults = {}
        spec_mtd = self.item.get(
            "spec_mtd_correction",
            defaults.get("spec_mtd_correction", {}),
        )
        if not isinstance(spec_mtd, Mapping):
            spec_mtd = {}
        normalization = self.item.get(
            "normalization",
            defaults.get("normalization", {}),
        )
        if not isinstance(normalization, Mapping):
            normalization = {}

        def numeric_text(value: object) -> str:
            return "" if value is None else f"{float(value):g}"

        self.general_vars: dict[str, tk.Variable] = {
            "equipment_id": tk.StringVar(value=equipment_id),
            "service": tk.StringVar(value=str(self.item.get("service", ""))),
            "area": tk.StringVar(value=numeric_text(self.item.get("area_ft2"))),
            "clean_u": tk.StringVar(value=numeric_text(self.item.get("clean_u"))),
            "dirty_u": tk.StringVar(value=numeric_text(self.item.get("dirty_u"))),
            "correction": tk.StringVar(
                value=numeric_text(self.item.get("correction_factor", 1.0))
            ),
            "flow_scale": tk.StringVar(
                value=numeric_text(
                    self.item.get(
                        "flow_scale_to_lb_per_hr",
                        defaults.get("flow_scale_to_lb_per_hr", 1.0),
                    )
                )
            ),
            "duty": tk.StringVar(
                value=DUTY_NAMES.get(
                    str(self.item.get("duty_method", "auto")),
                    DUTY_NAMES["auto"],
                )
            ),
            "spec_enabled": tk.BooleanVar(value=bool(spec_mtd.get("enabled"))),
            "spec_mtd_f": tk.StringVar(
                value=numeric_text(spec_mtd.get("spec_mtd_f"))
            ),
            "normalization_enabled": tk.BooleanVar(
                value=bool(normalization.get("enabled"))
            ),
            "normalization_exponent": tk.StringVar(
                value=numeric_text(normalization.get("exponent", 0.8))
            ),
            "reference_hot_flow": tk.StringVar(
                value=numeric_text(normalization.get("reference_hot_flow"))
            ),
            "reference_cold_flow": tk.StringVar(
                value=numeric_text(normalization.get("reference_cold_flow"))
            ),
        }
        self.side_edit_vars: dict[str, dict[str, tk.Variable]] = {}
        for side in ("hot", "cold"):
            side_config = self.item.get(side, {})
            if not isinstance(side_config, Mapping):
                side_config = {}
            cp = side_config.get("cp", {})
            if not isinstance(cp, Mapping):
                cp = {}
            flow = side_flow_configuration(self.item, side)
            mode = str(cp.get("mode", "fixed"))
            self.side_edit_vars[side] = {
                "flow_unit": tk.StringVar(
                    value=FLOW_UNIT_NAMES.get(str(flow.get("unit")), "lb/hr")
                ),
                "density": tk.StringVar(
                    value=numeric_text(flow.get("density_lb_per_gal"))
                ),
                "mode": tk.StringVar(value=CP_MODE_NAMES.get(mode, "Fixed Cp")),
                "value": tk.StringVar(value=numeric_text(cp.get("value"))),
                "percent_source": tk.StringVar(
                    value=PERCENT_SOURCE_NAMES.get(
                        str(cp.get("glycerine_percent_source", "fixed")),
                        "Fixed %",
                    )
                ),
                "percent": tk.StringVar(
                    value=numeric_text(cp.get("glycerine_percent"))
                ),
                "percent_role": tk.StringVar(
                    value=str(
                        cp.get("glycerine_percent_tag_role")
                        or f"{side}_glycerine_pct"
                    )
                ),
            }

        tags = self.item.get("tags", {})
        self.tags: dict[str, dict[str, Any]] = {
            str(role): copy.deepcopy(dict(binding))
            for role, binding in (tags.items() if isinstance(tags, Mapping) else ())
            if isinstance(binding, Mapping)
        }
        self._mapping_role = ""

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)
        ttk.Label(
            body,
            text=f"Imported worksheet setup for {equipment_id}",
            style="PL.Section.TLabel",
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(
            body,
            text=(
                "Review and edit the staged values below. Nothing is written until "
                "you return to the workbook review and import the selected sheets."
            ),
            style="PL.Subtitle.TLabel",
            wraplength=850,
        ).grid(row=1, column=0, sticky="ew", pady=(3, 10))

        notebook = ttk.Notebook(body)
        notebook.grid(row=2, column=0, sticky="nsew")
        general = ttk.Frame(notebook, padding=12)
        hot = ttk.Frame(notebook, padding=12)
        cold = ttk.Frame(notebook, padding=12)
        mappings = ttk.Frame(notebook, padding=12)
        notebook.add(general, text="General & advanced")
        notebook.add(hot, text="Hot side")
        notebook.add(cold, text="Cold side")
        notebook.add(mappings, text="Historian mappings")
        self._build_general_tab(general)
        self._build_side_tab(hot, "hot")
        self._build_side_tab(cold, "cold")
        self._build_mapping_tab(mappings)

        buttons = ttk.Frame(body)
        buttons.grid(row=3, column=0, sticky="e", pady=(12, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(
            buttons,
            text="Use changes",
            command=self._accept,
            style="PL.Primary.TButton",
        ).pack(side="right", padx=(0, 7))
        self.bind("<Escape>", lambda _event: self.destroy())

    def _build_general_tab(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(1, weight=1)
        fields = (
            ("Equipment ID", "equipment_id"),
            ("Service / description", "service"),
            ("Area (ft²)", "area"),
            ("Clean U", "clean_u"),
            ("Dirty U", "dirty_u"),
            ("Fixed LMTD correction factor", "correction"),
            ("Legacy flow multiplier to lb/hr", "flow_scale"),
        )
        for row, (label, key) in enumerate(fields):
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=3)
            state = "readonly" if key == "equipment_id" else "normal"
            ttk.Entry(
                parent,
                textvariable=self.general_vars[key],
                state=state,
            ).grid(row=row, column=1, sticky="ew", padx=(12, 0), pady=3)
        row = len(fields)
        ttk.Label(parent, text="Duty method").grid(row=row, column=0, sticky="w", pady=3)
        ttk.Combobox(
            parent,
            textvariable=self.general_vars["duty"],
            values=tuple(DUTY_LABELS),
            state="readonly",
        ).grid(row=row, column=1, sticky="ew", padx=(12, 0), pady=3)

        advanced = ttk.LabelFrame(parent, text="Advanced", padding=10)
        advanced.grid(row=row + 1, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        advanced.columnconfigure(1, weight=1)
        ttk.Checkbutton(
            advanced,
            text="Calculate correction from spec-sheet MTD / current LMTD",
            variable=self.general_vars["spec_enabled"],
        ).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(advanced, text="Spec-sheet MTD / corrected LMTD (°F)").grid(
            row=1, column=0, sticky="w", pady=(5, 3)
        )
        ttk.Entry(
            advanced,
            textvariable=self.general_vars["spec_mtd_f"],
        ).grid(row=1, column=1, sticky="ew", padx=(12, 0), pady=(5, 3))
        ttk.Checkbutton(
            advanced,
            text="Enable flow normalization",
            variable=self.general_vars["normalization_enabled"],
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 2))
        for row_number, (label, key) in enumerate(
            (
                ("Normalization exponent", "normalization_exponent"),
                ("Reference hot flow", "reference_hot_flow"),
                ("Reference cold flow", "reference_cold_flow"),
            ),
            start=3,
        ):
            ttk.Label(advanced, text=label).grid(
                row=row_number, column=0, sticky="w", pady=3
            )
            ttk.Entry(advanced, textvariable=self.general_vars[key]).grid(
                row=row_number, column=1, sticky="ew", padx=(12, 0), pady=3
            )

    def _build_side_tab(self, parent: ttk.Frame, side: str) -> None:
        parent.columnconfigure(1, weight=1)
        variables = self.side_edit_vars[side]
        ttk.Label(
            parent,
            text=f"{side.title()}-side flow and heat capacity",
            style="PL.Section.TLabel",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        ttk.Label(parent, text="Flow unit").grid(row=1, column=0, sticky="w", pady=3)
        ttk.Combobox(
            parent,
            textvariable=variables["flow_unit"],
            values=tuple(FLOW_UNIT_LABELS),
            state="readonly",
        ).grid(row=1, column=1, sticky="ew", padx=(12, 0), pady=3)
        ttk.Label(parent, text="Density (lb/gal; required for GPM)").grid(
            row=2, column=0, sticky="w", pady=3
        )
        ttk.Entry(parent, textvariable=variables["density"]).grid(
            row=2, column=1, sticky="ew", padx=(12, 0), pady=3
        )
        ttk.Label(parent, text="Cp method").grid(row=3, column=0, sticky="w", pady=3)
        ttk.Combobox(
            parent,
            textvariable=variables["mode"],
            values=tuple(CP_MODE_LABELS),
            state="readonly",
        ).grid(row=3, column=1, sticky="ew", padx=(12, 0), pady=3)
        side_fields = (
            ("Fixed Cp", "value"),
            ("Glycerine percentage source", "percent_source"),
            ("Fixed glycerine percentage", "percent"),
            ("Glycerine percentage tag role", "percent_role"),
        )
        for row, (label, key) in enumerate(side_fields, start=4):
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=3)
            if key == "percent_source":
                widget: tk.Widget = ttk.Combobox(
                    parent,
                    textvariable=variables[key],
                    values=tuple(PERCENT_SOURCE_LABELS),
                    state="readonly",
                )
            else:
                widget = ttk.Entry(parent, textvariable=variables[key])
            widget.grid(row=row, column=1, sticky="ew", padx=(12, 0), pady=3)

    def _build_mapping_tab(self, parent: ttk.Frame) -> None:
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(0, weight=1)
        self.mapping_tree = ttk.Treeview(
            parent,
            columns=("role", "tag", "server", "map", "description"),
            show="headings",
            selectmode="browse",
            height=10,
        )
        for column, heading, width in (
            ("role", "Role", 145),
            ("tag", "Tag", 180),
            ("server", "Server", 110),
            ("map", "Map", 120),
            ("description", "Description", 210),
        ):
            self.mapping_tree.heading(column, text=heading)
            self.mapping_tree.column(column, width=width, anchor="w")
        self.mapping_tree.grid(row=0, column=0, sticky="nsew")
        mapping_scroll = ttk.Scrollbar(
            parent, orient="vertical", command=self.mapping_tree.yview
        )
        mapping_scroll.grid(row=0, column=1, sticky="ns")
        self.mapping_tree.configure(yscrollcommand=mapping_scroll.set)
        self.mapping_tree.bind("<<TreeviewSelect>>", self._mapping_selected)

        editor = ttk.LabelFrame(parent, text="Selected mapping", padding=9)
        editor.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        editor.columnconfigure(1, weight=1)
        self.mapping_vars = {
            key: tk.StringVar()
            for key in ("role", "tag", "server", "map", "description", "units")
        }
        for row, (label, key) in enumerate(
            (
                ("Role", "role"),
                ("Tag", "tag"),
                ("Server", "server"),
                ("Map", "map"),
                ("Description", "description"),
                ("Units", "units"),
            )
        ):
            ttk.Label(editor, text=label).grid(row=row, column=0, sticky="w", pady=2)
            ttk.Entry(
                editor,
                textvariable=self.mapping_vars[key],
                state="readonly" if key == "role" else "normal",
            ).grid(row=row, column=1, sticky="ew", padx=(10, 0), pady=2)
        ttk.Button(
            editor,
            text="Update selected mapping",
            command=self._store_mapping,
        ).grid(row=6, column=1, sticky="e", pady=(7, 0))

        roles = list(TAG_ROLES)
        roles.extend(role for role in self.tags if role not in roles)
        for role in roles:
            self.tags.setdefault(role, {"tag": "", "server": "", "map": ""})
            self._update_mapping_row(role)
        children = self.mapping_tree.get_children()
        if children:
            self.mapping_tree.selection_set(children[0])
            self.mapping_tree.focus(children[0])
            self._mapping_selected()

    def _update_mapping_row(self, role: str) -> None:
        binding = self.tags.get(role, {})
        values = (
            role,
            str(binding.get("tag", "")),
            str(binding.get("server", "")),
            str(binding.get("map", "")),
            str(binding.get("description", "")),
        )
        if self.mapping_tree.exists(role):
            self.mapping_tree.item(role, values=values)
        else:
            self.mapping_tree.insert("", "end", iid=role, values=values)

    def _mapping_selected(self, _event: object | None = None) -> None:
        selected = self.mapping_tree.selection()
        if not selected:
            return
        role = selected[0]
        if self._mapping_role and self._mapping_role != role:
            self._store_mapping()
        self._mapping_role = role
        binding = self.tags.get(role, {})
        self.mapping_vars["role"].set(role)
        for key in ("tag", "server", "map", "description", "units"):
            self.mapping_vars[key].set(str(binding.get(key, "")))

    def _store_mapping(self) -> None:
        role = self._mapping_role
        if not role:
            return
        binding = self.tags.setdefault(role, {})
        for key in ("tag", "server", "map", "description", "units"):
            binding[key] = self.mapping_vars[key].get().strip()
        self._update_mapping_row(role)

    def _collect(self) -> dict[str, Any]:
        self._store_mapping()
        item = copy.deepcopy(self.item)
        item["service"] = self.general_vars["service"].get().strip()
        item["area_ft2"] = _number(self.general_vars["area"].get(), "Area")
        if item["area_ft2"] <= 0:
            raise ValueError("Area must be greater than zero.")
        for target, key, label in (
            ("clean_u", "clean_u", "Clean U"),
            ("dirty_u", "dirty_u", "Dirty U"),
        ):
            value = _number(self.general_vars[key].get(), label, optional=True)
            if value is not None and value <= 0:
                raise ValueError(f"{label} must be greater than zero.")
            item[target] = value
        item["correction_factor"] = _number(
            self.general_vars["correction"].get(), "Correction factor"
        )
        if item["correction_factor"] <= 0:
            raise ValueError("Correction factor must be greater than zero.")
        spec_mtd_f = _number(
            self.general_vars["spec_mtd_f"].get(),
            "Spec-sheet MTD / corrected LMTD",
            optional=True,
        )
        spec_enabled = bool(self.general_vars["spec_enabled"].get())
        if spec_mtd_f is not None and spec_mtd_f <= 0:
            raise ValueError("Spec-sheet MTD / corrected LMTD must be greater than zero.")
        if spec_enabled and spec_mtd_f is None:
            raise ValueError(
                "Enter a spec-sheet MTD / corrected LMTD, or turn off that correction."
            )
        item["spec_mtd_correction"] = {
            "enabled": spec_enabled,
            "spec_mtd_f": spec_mtd_f,
        }
        item["flow_scale_to_lb_per_hr"] = _number(
            self.general_vars["flow_scale"].get(), "Flow multiplier"
        )
        if item["flow_scale_to_lb_per_hr"] <= 0:
            raise ValueError("Flow multiplier must be greater than zero.")
        item["duty_method"] = DUTY_LABELS.get(
            self.general_vars["duty"].get(), "auto"
        )

        for side in ("hot", "cold"):
            variables = self.side_edit_vars[side]
            unit = FLOW_UNIT_LABELS.get(variables["flow_unit"].get(), "lb_per_hr")
            density = _number(
                variables["density"].get(),
                f"{side.title()}-side density",
                optional=True,
            )
            if density is not None and density <= 0:
                raise ValueError(
                    f"{side.title()}-side density must be greater than zero."
                )
            item.setdefault(side, {})["flow"] = {
                "unit": unit,
                "density_lb_per_gal": density,
            }
            mode = CP_MODE_LABELS.get(variables["mode"].get(), "fixed")
            if mode == "fixed":
                cp: dict[str, Any] = {
                    "mode": "fixed",
                    "value": _number(
                        variables["value"].get(),
                        f"{side.title()} Cp",
                        optional=True,
                    ),
                }
                if cp["value"] is not None and cp["value"] <= 0:
                    raise ValueError(f"{side.title()} Cp must be greater than zero.")
            else:
                percent = _number(
                    variables["percent"].get(),
                    f"{side.title()} glycerine %",
                    optional=True,
                )
                if percent is not None and not 0 <= percent <= 100:
                    raise ValueError(
                        f"{side.title()} glycerine % must be between 0 and 100."
                    )
                cp = {
                    "mode": "glycerine_water",
                    "profile": "glycerine_water_demo",
                    "glycerine_percent_source": PERCENT_SOURCE_LABELS.get(
                        variables["percent_source"].get(), "fixed"
                    ),
                    "glycerine_percent": percent,
                    "glycerine_percent_tag_role": variables[
                        "percent_role"
                    ].get().strip(),
                }
            item.setdefault(side, {})["cp"] = cp

        exponent = _number(
            self.general_vars["normalization_exponent"].get(),
            "Normalization exponent",
        )
        if exponent <= 0:
            raise ValueError("Normalization exponent must be greater than zero.")
        item["normalization"] = {
            "enabled": bool(self.general_vars["normalization_enabled"].get()),
            "exponent": exponent,
            "reference_hot_flow": _number(
                self.general_vars["reference_hot_flow"].get(),
                "Reference hot flow",
                optional=True,
            ),
            "reference_cold_flow": _number(
                self.general_vars["reference_cold_flow"].get(),
                "Reference cold flow",
                optional=True,
            ),
        }
        for key in ("reference_hot_flow", "reference_cold_flow"):
            value = item["normalization"][key]
            if value is not None and value <= 0:
                raise ValueError(
                    f"{key.replace('_', ' ').title()} must be greater than zero."
                )
        item["tags"] = copy.deepcopy(self.tags)
        return canonicalize_equipment_config(item)

    def _accept(self) -> None:
        try:
            item = self._collect()
            issues = validate_imported_equipment(item)
            errors = tuple(issue for issue in issues if issue.level == "error")
            if errors:
                raise ValueError(
                    "Fix these setup values before using the staged changes:\n\n"
                    + "\n".join(f"• {issue.display}" for issue in errors)
                )
        except ValueError as exc:
            messagebox.showwarning("Imported equipment setup", str(exc), parent=self)
            return
        self.result = (item, issues)
        self.destroy()


class EquipmentWorkbookImportDialog(tk.Toplevel):
    """Preview every worksheet and import the valid exchanger subset."""

    def __init__(
        self,
        parent: tk.Misc,
        result: WorkbookImportResult,
        *,
        active_ids: Sequence[str],
        hidden_ids: Sequence[str],
    ) -> None:
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title(f"Import exchanger workbook — {result.path.name}")
        self.transient(parent)
        self.minsize(760, 520)
        set_preferred_window_size(self, 1040, 680)
        self.grab_set()
        self.result: tuple[SheetImportResult, ...] | None = None
        self._workbook_result = result
        self._sheet_by_iid: dict[str, SheetImportResult] = {}
        self._included_iids = {
            str(index) for index, sheet in enumerate(result.sheets) if sheet.importable
        }
        self._active_ids = {str(value).casefold() for value in active_ids}
        self._hidden_ids = {str(value).casefold() for value in hidden_ids}

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=3)
        body.rowconfigure(4, weight=2)

        importable = result.importable_sheets
        rejected = result.rejected_sheets
        skipped = result.skipped_sheets
        warnings = sum(len(item.warnings) for item in importable)
        summary = (
            f"{len(importable)} exchanger sheet(s) ready • "
            f"{len(rejected)} with errors • {len(skipped)} skipped"
        )
        if warnings:
            summary += f" • {warnings} warning(s)"
        self.summary_label = ttk.Label(
            body,
            text=summary,
            style="PL.Section.TLabel",
        )
        self.summary_label.grid(row=0, column=0, sticky="w")
        guidance = (
            "Click the Import? column or press Space to include/exclude a valid sheet. "
            "Double-click a detected exchanger to review and edit its Equipment Setup "
            "values. Sheets with errors become selectable after their setup is fixed."
        )
        if result.file_issues:
            guidance += " " + " ".join(issue.display for issue in result.file_issues)
        ttk.Label(
            body,
            text=guidance,
            style="PL.Subtitle.TLabel",
            wraplength=970,
        ).grid(row=1, column=0, sticky="ew", pady=(3, 9))

        tree_frame = ttk.Frame(body)
        tree_frame.grid(row=2, column=0, sticky="nsew")
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            tree_frame,
            columns=("included", "sheet", "equipment", "format", "action", "status"),
            show="headings",
            selectmode="browse",
        )
        headings = {
            "included": "Import?",
            "sheet": "Worksheet",
            "equipment": "Equipment",
            "format": "Detected layout",
            "action": "Action",
            "status": "Validation",
        }
        widths = {
            "included": 65,
            "sheet": 210,
            "equipment": 125,
            "format": 145,
            "action": 105,
            "status": 170,
        }
        for column, heading in headings.items():
            self.tree.heading(column, text=heading)
            self.tree.column(column, width=widths[column], anchor="w")
        self.tree.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(
            tree_frame,
            orient="vertical",
            command=self.tree.yview,
        )
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(
            tree_frame,
            orient="horizontal",
            command=self.tree.xview,
        )
        horizontal.grid(row=1, column=0, sticky="ew")
        self.tree.configure(
            yscrollcommand=vertical.set,
            xscrollcommand=horizontal.set,
        )
        self.tree.tag_configure("error", foreground="#9E2A2B")
        self.tree.tag_configure("warning", foreground="#9A6700")
        self.tree.tag_configure("skipped", foreground="#6B7280")
        self.tree.bind("<<TreeviewSelect>>", self._show_selected_details)
        self.tree.bind("<Button-1>", self._toggle_clicked)
        self.tree.bind("<space>", self._toggle_focused)
        self.tree.bind("<Double-1>", self._edit_double_clicked)

        for index, sheet in enumerate(result.sheets):
            iid = str(index)
            self._sheet_by_iid[iid] = sheet
            self.tree.insert("", "end", iid=iid)
            self._refresh_row(iid)

        ttk.Label(body, text="Worksheet details", style="PL.Section.TLabel").grid(
            row=3,
            column=0,
            sticky="w",
            pady=(10, 4),
        )
        details_frame = ttk.Frame(body)
        details_frame.grid(row=4, column=0, sticky="nsew")
        details_frame.columnconfigure(0, weight=1)
        details_frame.rowconfigure(0, weight=1)
        self.details = tk.Text(
            details_frame,
            height=7,
            wrap="word",
            state="disabled",
            font=("Segoe UI", 9),
        )
        self.details.grid(row=0, column=0, sticky="nsew")
        details_scroll = ttk.Scrollbar(
            details_frame,
            orient="vertical",
            command=self.details.yview,
        )
        details_scroll.grid(row=0, column=1, sticky="ns")
        self.details.configure(yscrollcommand=details_scroll.set)

        buttons = ttk.Frame(body)
        buttons.grid(row=5, column=0, sticky="ew", pady=(12, 0))
        ttk.Button(
            buttons,
            text="Select all valid",
            command=self._select_all_valid,
        ).pack(side="left")
        ttk.Button(
            buttons,
            text="Clear selection",
            command=self._clear_selection,
        ).pack(side="left", padx=(7, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        self.import_button = ttk.Button(
            buttons,
            text="",
            command=self._accept,
            style="PL.Primary.TButton",
        )
        self.import_button.pack(side="right", padx=(0, 7))
        self._update_import_button()
        self.bind("<Escape>", lambda _event: self.destroy())
        children = self.tree.get_children()
        if children:
            self.tree.selection_set(children[0])
            self.tree.focus(children[0])
            self._show_selected_details()

    @staticmethod
    def _format_label(source_format: str) -> str:
        return {
            "template-v1": "LENZ template",
            "template-v2": "LENZ template",
            "ignored": "Support sheet",
            "unrecognized": "Unrecognized",
        }.get(source_format, source_format or "Unknown")

    def _action_label(self, sheet: SheetImportResult) -> str:
        if not sheet.importable:
            return "Not imported"
        key = sheet.equipment_id.casefold()
        if key in self._hidden_ids:
            return "Restore + update"
        if key in self._active_ids:
            return "Update"
        return "Create"

    @property
    def reviewed_sheets(self) -> tuple[SheetImportResult, ...]:
        return tuple(
            self._sheet_by_iid[iid]
            for iid in self.tree.get_children()
        )

    def _refresh_row(self, iid: str) -> None:
        sheet = self._sheet_by_iid[iid]
        if sheet.importable:
            tag = "warning" if sheet.warnings else "ready"
            included = "Yes" if iid in self._included_iids else "No"
        elif sheet.errors:
            tag = "error"
            included = "—"
            self._included_iids.discard(iid)
        else:
            tag = "skipped"
            included = "—"
            self._included_iids.discard(iid)
        self.tree.item(
            iid,
            values=(
                included,
                sheet.sheet_name,
                sheet.equipment_id or "—",
                self._format_label(sheet.source_format),
                self._action_label(sheet),
                sheet.status,
            ),
            tags=(tag,),
        )

    def _toggle_iid(self, iid: str) -> None:
        sheet = self._sheet_by_iid.get(iid)
        if sheet is None or not sheet.importable:
            return
        if iid in self._included_iids:
            self._included_iids.remove(iid)
        else:
            self._included_iids.add(iid)
        self._refresh_row(iid)
        self._update_import_button()

    def _toggle_clicked(self, event: tk.Event) -> str | None:
        if self.tree.identify_region(event.x, event.y) != "cell":
            return None
        if self.tree.identify_column(event.x) != "#1":
            return None
        iid = self.tree.identify_row(event.y)
        if iid:
            self.tree.selection_set(iid)
            self.tree.focus(iid)
            self._toggle_iid(iid)
            self._show_selected_details()
        return "break"

    def _toggle_focused(self, _event: tk.Event | None = None) -> str:
        iid = self.tree.focus()
        if iid:
            self._toggle_iid(iid)
        return "break"

    def _select_all_valid(self) -> None:
        self._included_iids = {
            iid
            for iid, sheet in self._sheet_by_iid.items()
            if sheet.importable
        }
        for iid in self.tree.get_children():
            self._refresh_row(iid)
        self._update_import_button()

    def _clear_selection(self) -> None:
        self._included_iids.clear()
        for iid in self.tree.get_children():
            self._refresh_row(iid)
        self._update_import_button()

    def _update_import_button(self) -> None:
        count = len(self._included_iids)
        self.import_button.configure(
            text=f"Import {count} selected exchanger(s)",
            state="normal" if count else "disabled",
        )

    def _edit_double_clicked(self, event: tk.Event) -> str | None:
        iid = self.tree.identify_row(event.y)
        if not iid or self.tree.identify_column(event.x) == "#1":
            return None
        self._edit_iid(iid)
        return "break"

    def _edit_iid(self, iid: str) -> None:
        sheet = self._sheet_by_iid.get(iid)
        if sheet is None or sheet.equipment is None:
            messagebox.showinfo(
                "Worksheet setup preview",
                "This worksheet did not contain a detected exchanger setup to edit.",
                parent=self,
            )
            return
        dialog = ImportedEquipmentSetupDialog(self, sheet.equipment)
        self.wait_window(dialog)
        if dialog.result is None:
            return
        equipment, issues = dialog.result
        updated = replace(
            sheet,
            equipment=equipment,
            issues=issues,
            skipped_reason="",
        )
        self._sheet_by_iid[iid] = updated
        if updated.importable:
            self._included_iids.add(iid)
        self._refresh_row(iid)
        self.tree.selection_set(iid)
        self.tree.focus(iid)
        self._show_selected_details()
        self._update_summary()
        self._update_import_button()

    def _update_summary(self) -> None:
        sheets = self.reviewed_sheets
        importable = tuple(sheet for sheet in sheets if sheet.importable)
        rejected = tuple(
            sheet
            for sheet in sheets
            if sheet.equipment is not None and not sheet.importable
        )
        skipped = tuple(sheet for sheet in sheets if sheet.skipped_reason)
        warnings = sum(len(sheet.warnings) for sheet in importable)
        summary = (
            f"{len(importable)} exchanger sheet(s) ready • "
            f"{len(rejected)} with errors • {len(skipped)} skipped"
        )
        if warnings:
            summary += f" • {warnings} warning(s)"
        self.summary_label.configure(text=summary)

    def _show_selected_details(self, _event: object | None = None) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        sheet = self._sheet_by_iid[selected[0]]
        lines = [
            f"Worksheet: {sheet.sheet_name}",
            f"Detected layout: {self._format_label(sheet.source_format)}",
        ]
        if sheet.equipment_id:
            lines.append(f"Equipment ID: {sheet.equipment_id}")
        if sheet.skipped_reason:
            lines.extend(("", f"SKIPPED: {sheet.skipped_reason}"))
        if sheet.issues:
            lines.append("")
            lines.extend(
                f"{issue.level.upper()}: {issue.display}"
                for issue in sheet.issues
            )
        elif sheet.importable:
            lines.extend(("", "READY: All required U-value inputs are complete."))
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", "\n".join(lines))
        self.details.configure(state="disabled")

    def _accept(self) -> None:
        self.result = tuple(
            self._sheet_by_iid[iid]
            for iid in self.tree.get_children()
            if iid in self._included_iids and self._sheet_by_iid[iid].importable
        )
        self.destroy()


class CleaningEventDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Misc,
        event: Mapping[str, Any] | None = None,
        *,
        initial_timestamp: str = "",
    ) -> None:
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Cleaning event")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: dict[str, str] | None = None
        self.timestamp_var = tk.StringVar(
            value=str(
                (event or {}).get("occurred_at")
                or initial_timestamp
                or datetime.now().strftime("%Y-%m-%d %H:%M")
            )
        )
        self.type_var = tk.StringVar(
            value=str((event or {}).get("cleaning_type") or "")
        )
        self.date_only_var = tk.BooleanVar(
            value=(
                event_date_precision(event or {}) == DATE_PRECISION_DATE_ONLY
                or (event is None and len(initial_timestamp.strip()) == 10)
            )
        )
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        ttk.Label(body, text="Cleaning date or date/time").grid(
            row=0, column=0, sticky="w", pady=3
        )
        timestamp = ttk.Frame(body)
        timestamp.grid(row=0, column=1, sticky="ew", pady=3)
        timestamp.columnconfigure(0, weight=1)
        ttk.Entry(timestamp, textvariable=self.timestamp_var, width=25).grid(
            row=0, column=0, sticky="ew"
        )
        ttk.Button(
            timestamp,
            text="Pick…",
            command=self._pick_timestamp,
        ).grid(row=0, column=1, padx=(6, 0))
        ttk.Checkbutton(
            body,
            text="Time unknown — exclude the entire cleaning date from evidence",
            variable=self.date_only_var,
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(3, 6))
        ttk.Label(body, text="Cleaning type").grid(
            row=2, column=0, sticky="w", pady=3
        )
        ttk.Entry(body, textvariable=self.type_var, width=34).grid(
            row=2, column=1, sticky="ew", pady=3
        )
        ttk.Label(body, text="Notes").grid(row=3, column=0, sticky="nw", pady=3)
        self.notes_text = tk.Text(body, width=40, height=4, wrap="word")
        self.notes_text.grid(row=3, column=1, sticky="ew", pady=3)
        self.notes_text.insert("1.0", str((event or {}).get("notes") or ""))
        buttons = ttk.Frame(body)
        buttons.grid(row=4, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(
            buttons,
            text="Save",
            command=self._accept,
            style="PL.Primary.TButton",
        ).pack(
            side="right", padx=(0, 6)
        )
        self.bind("<Escape>", lambda _event: self.destroy())

    def _pick_timestamp(self) -> None:
        dialog = DateTimeDialog(
            self,
            title="Choose cleaning date and time",
            value=self.timestamp_var.get(),
        )
        self.wait_window(dialog)
        if dialog.result is not None:
            self.timestamp_var.set(dialog.result)

    def _accept(self) -> None:
        timestamp_text = self.timestamp_var.get().strip()
        try:
            timestamp = parse_datetime(timestamp_text)
        except ValueError as exc:
            messagebox.showwarning("Cleaning event", str(exc), parent=self)
            return
        date_only = self.date_only_var.get() or len(timestamp_text) == 10
        self.result = {
            "occurred_at": (
                timestamp.date().isoformat()
                if date_only
                else timestamp.isoformat(sep=" ", timespec="seconds")
            ),
            "date_precision": (
                DATE_PRECISION_DATE_ONLY
                if date_only
                else DATE_PRECISION_EXACT_TIME
            ),
            "cleaning_type": self.type_var.get().strip(),
            "notes": self.notes_text.get("1.0", "end-1c").strip(),
        }
        self.destroy()


class EvidenceRangeDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Misc,
        ranges: Mapping[str, str],
    ) -> None:
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Select U-reference evidence ranges")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: dict[str, str] | None = None
        self.variables = {
            key: tk.StringVar(value=str(ranges.get(key, "")))
            for key in ("dirty_start", "dirty_end", "clean_start", "clean_end")
        }
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        for row, (label, key) in enumerate(
            (
                ("Dirty evidence start", "dirty_start"),
                ("Dirty evidence end", "dirty_end"),
                ("Clean evidence start", "clean_start"),
                ("Clean evidence end", "clean_end"),
            )
        ):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", pady=3)
            controls = ttk.Frame(body)
            controls.grid(row=row, column=1, sticky="ew", pady=3, padx=(8, 0))
            controls.columnconfigure(0, weight=1)
            ttk.Entry(
                controls,
                textvariable=self.variables[key],
                width=25,
            ).grid(row=0, column=0, sticky="ew")
            ttk.Button(
                controls,
                text="Pick…",
                command=lambda variable=self.variables[key], title=label: self._pick(
                    variable,
                    title,
                ),
            ).grid(row=0, column=1, padx=(5, 0))
        ttk.Label(
            body,
            text=(
                "The current run conditions will be applied inside both ranges. "
                "Adjust these timestamps to include only the operation you trust."
            ),
            wraplength=440,
            style="PL.Subtitle.TLabel",
        ).grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 10))
        buttons = ttk.Frame(body)
        buttons.grid(row=5, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="Later", command=self.destroy).pack(side="right")
        ttk.Button(
            buttons,
            text="Calculate",
            command=self._accept,
            style="PL.Primary.TButton",
        ).pack(
            side="right", padx=(0, 6)
        )

    def _pick(self, variable: tk.StringVar, title: str) -> None:
        dialog = DateTimeDialog(self, title=title, value=variable.get())
        self.wait_window(dialog)
        if dialog.result is not None:
            variable.set(dialog.result)

    def _accept(self) -> None:
        try:
            parsed = {
                key: parse_datetime(variable.get())
                for key, variable in self.variables.items()
            }
            if parsed["dirty_start"] >= parsed["dirty_end"]:
                raise ValueError("Dirty evidence end must be after its start.")
            if parsed["clean_start"] >= parsed["clean_end"]:
                raise ValueError("Clean evidence end must be after its start.")
        except ValueError as exc:
            messagebox.showwarning("Evidence ranges", str(exc), parent=self)
            return
        self.result = {
            key: value.isoformat(sep=" ", timespec="seconds")
            for key, value in parsed.items()
        }
        self.destroy()


class UValueApp(APP_BASE):
    def __init__(self) -> None:
        apply_lenz_windows_identity()
        super().__init__()
        self.title("LENZ — Heat Exchanger U-Value")
        set_preferred_window_size(self, 1420, 920)
        self.minsize(900, 600)
        self.catalog = CatalogStore()
        self.equipment_audit_log = EquipmentAuditLog()
        self.learning_store = LearningStore()
        self.condition_tags = self._configured_condition_tags()
        self.profiles = load_fluid_profiles()
        self.current: dict[str, Any] | None = None
        self.conditions: list[Condition] = []
        self.last_samples: tuple[UValueSample, ...] = ()
        self.last_summary: UValueSummary | None = None
        self.last_clean_date: datetime | None = None
        self.last_clean_date_precision = DATE_PRECISION_EXACT_TIME
        self.last_analysis_equipment_id: str | None = None
        self.last_analysis_profile_id: str | None = None
        self.last_analysis_start: datetime | None = None
        self.last_analysis_end: datetime | None = None
        self.last_analysis_item: dict[str, Any] | None = None
        self.last_rejected_glycerine_percent = 0
        self.last_sample_seconds = DEFAULT_TREND_INTERVAL_SECONDS
        self._time_range_history: list[tuple[str, str]] = []
        self._prewarm_started = False
        self._prewarm_after_id: str | None = None
        self._run_repository_lock = threading.Lock()
        self._run_repository: HistorianRepository | None = None
        self._run_cancel_requested = threading.Event()
        self._run_active = False
        self._readiness_after_id: str | None = None
        self._main_pane_resize_after_id: str | None = None
        self._duty_reconciliation_after_id: str | None = None
        self._learning_busy = False
        self._selected_learning_event_id: str | None = None
        self._learning_wheel_bindings: list[tuple[str, str]] = []
        self.show_chart_legends_var = tk.BooleanVar(value=True)
        self.trend_interval_var = tk.StringVar(
            value=trend_interval_label(DEFAULT_TREND_INTERVAL_SECONDS)
        )
        self.show_rolling_average_var = tk.BooleanVar(value=True)
        self.rolling_average_samples_var = tk.IntVar(value=15)
        self.connect_discontinuities_var = tk.BooleanVar(value=False)
        self.custom_plot_window: PlotDialog | None = None
        self.custom_plot_mode = CHART_MODE_SEPARATE
        self.custom_plot_options = PythonPlotOptions(
            title="U-value and duty-mismatch trends",
        )
        self.custom_excel_options = ExcelPlotOptions()
        self.custom_excel_tags: tuple[TagIdentity, ...] = ()
        self.last_implementation_history: tuple[Mapping[str, Any], ...] = ()
        self.learning_show_clean_var = tk.BooleanVar(value=True)
        self.learning_show_dirty_var = tk.BooleanVar(value=True)
        self.learning_plot_window: PlotDialog | None = None
        self.learning_plot_mode = CHART_MODE_SEPARATE
        self.learning_plot_options = PythonPlotOptions(
            title="Implemented Clean/Dirty U history",
        )
        self.learning_excel_options = ExcelPlotOptions()
        self.learning_excel_tags: tuple[TagIdentity, ...] = ()
        self.saved_config_paths: dict[str, Path] = {}
        self.active_config_path: Path | None = None
        self._prewarm_message = "Connecting to live Aspen in the background…"
        self._configure_styles()
        self._build()
        self._refresh_analysis_configs()
        self._refresh_equipment()
        if self.catalog.equipment:
            first = self.equipment_tree.get_children()[0]
            self.equipment_tree.selection_set(first)
            self.equipment_tree.focus(first)
            self._equipment_selected()
        if SOURCES["live"].kind == "live-ip21":
            self._prewarm_after_id = self.after_idle(self._start_live_prewarm)

    def _configure_styles(self) -> None:
        configure_lenz_theme(self)

    def _resize_condition_list(self, event: tk.Event) -> None:
        if event.widget is not self or not hasattr(self, "condition_tree"):
            return
        rows = 3 if event.height >= 850 else 2 if event.height >= 740 else 1
        if rows != self._condition_tree_rows:
            self._condition_tree_rows = rows
            self.condition_tree.configure(height=rows)

    def _resize_main_pane(self, event: tk.Event | None = None) -> None:
        if event is not None and event.widget is not self:
            return
        if not hasattr(self, "main_pane"):
            return
        desired = max(190, min(250, round(self.winfo_width() * 0.22)))
        try:
            if self.main_pane.sashpos(0) != desired:
                self.main_pane.sashpos(0, desired)
        except tk.TclError:
            pass

    def _schedule_main_pane_resize(self, event: tk.Event | None = None) -> None:
        if event is not None and event.widget is not self:
            return
        if self._main_pane_resize_after_id is None:
            self._main_pane_resize_after_id = self.after_idle(
                self._apply_main_pane_resize
            )

    def _apply_main_pane_resize(self) -> None:
        self._main_pane_resize_after_id = None
        self._resize_main_pane()

    def _start_live_prewarm(self) -> None:
        self._prewarm_after_id = None
        if self._prewarm_started:
            return
        item = self.current or (
            self.catalog.equipment[0] if self.catalog.equipment else None
        )
        identities = equipment_identities(item) if item is not None else ()
        if not identities:
            return
        self._prewarm_started = True
        if not self._run_active:
            self.run_button.configure(state="disabled")
        self.status_var.set(self._prewarm_message)
        threading.Thread(
            target=self._prewarm_live_historian,
            args=(identities,),
            daemon=True,
        ).start()

    def _prewarm_live_historian(
        self,
        identities: tuple[TagIdentity, ...],
    ) -> None:
        live_tags: tuple[TagIdentity, ...] = ()
        try:
            from lenz.live_ip21 import warm_live_ip21

            warmed = warm_live_ip21(identities)
            live_tags = warmed.tags
        except Exception as exc:  # noqa: BLE001 - surface a non-blocking readiness result
            message = f"Live Aspen connection check failed: {exc}"
        else:
            message = "Live Aspen is connected and ready for U-value analysis."
        try:
            self.after(
                0,
                lambda: self._prewarm_complete(message, live_tags),
            )
        except tk.TclError:
            pass

    def _prewarm_complete(
        self,
        message: str,
        live_tags: Sequence[TagIdentity] = (),
    ) -> None:
        if live_tags:
            combined = (*live_tags, *self.condition_tags)
            self.condition_tags = matching_condition_tags(
                "",
                combined,
                limit=len(combined),
            )
        if self.status_var.get() == self._prewarm_message:
            self.status_var.set(message)
        if not self._run_active:
            self.run_button.configure(state="normal")

    def _configured_condition_tags(self) -> tuple[TagIdentity, ...]:
        identities: list[TagIdentity] = []
        for equipment in self.catalog.equipment:
            identities.extend(equipment_identities(equipment))
        source = SOURCES["live"]
        if source.kind != "live-ip21":
            repository = HistorianRepository(source)
            try:
                identities.extend(repository.list_tags())
            except Exception:
                # The local catalog is an optional type-ahead enhancement. A
                # missing or unreadable snapshot must not prevent U analysis.
                pass
            finally:
                repository.close()
        return matching_condition_tags("", identities, limit=len(identities))

    def _build(self) -> None:
        header, self.close_button = build_workspace_header(
            self,
            title="Heat Exchanger U-Value",
            subtitle="Editable equipment • read-only historian",
            action_text="Close",
            action_command=self.destroy,
            padding=(18, 14, 18, 8),
        )
        header.pack(fill="x")

        pane = ttk.Panedwindow(self, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        self.main_pane = pane
        left = ttk.Frame(pane, padding=(4, 4, 10, 4))
        right = ttk.Frame(pane, padding=(10, 4, 4, 4))
        pane.add(left, weight=0)
        pane.add(right, weight=1)
        self._build_equipment_list(left)
        self.notebook = ttk.Notebook(right)
        self.notebook.pack(fill="both", expand=True)
        self.analyze_tab = ttk.Frame(self.notebook, padding=14)
        self.trends_tab = ttk.Frame(self.notebook, padding=14)
        self.reconciliation_tab = ttk.Frame(self.notebook, padding=14)
        self.learning_tab = ttk.Frame(self.notebook, padding=14)
        self.configure_tab = ttk.Frame(self.notebook, padding=14)
        self.notebook.add(self.analyze_tab, text="Analyze U")
        self.notebook.add(self.trends_tab, text="Trends")
        self.notebook.add(
            self.reconciliation_tab,
            text="Duty Reconciliation",
        )
        self.notebook.add(self.learning_tab, text="U Reference Learning")
        self.notebook.add(self.configure_tab, text="Equipment Setup")
        self._build_analyze(self.analyze_tab)
        self._build_trends(self.trends_tab)
        self._build_duty_reconciliation(self.reconciliation_tab)
        self._build_learning(self.learning_tab)
        self._bind_learning_page_scrolling()
        self._build_configure(self.configure_tab)
        self.bind("<Configure>", self._schedule_main_pane_resize, add="+")
        self.bind("<Map>", self._schedule_main_pane_resize, add="+")
        self._schedule_main_pane_resize()

    def _bind_learning_page_scrolling(self) -> None:
        """Route wheel events from anywhere inside U Reference Learning."""
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            try:
                binding_id = self.bind(
                    sequence,
                    self._on_learning_page_mousewheel,
                    add="+",
                )
            except tk.TclError:
                continue
            if binding_id:
                self._learning_wheel_bindings.append((sequence, binding_id))

    def _on_learning_page_mousewheel(self, event: tk.Event) -> str | None:
        try:
            if self.notebook.select() != str(self.learning_tab):
                return None
        except tk.TclError:
            return None
        widget = getattr(event, "widget", None)
        page_path = str(self.learning_page)
        widget_path = str(widget) if widget is not None else ""
        if widget_path != page_path and not widget_path.startswith(f"{page_path}."):
            return None
        steps = self.learning_page._wheel_steps(event)
        if not steps:
            return None
        if self.learning_page._inner_widget_can_scroll(widget, steps):
            return "break"
        self.learning_page.canvas.yview_scroll(steps * 3, "units")
        return "break"

    def _build_equipment_list(self, parent: ttk.Frame) -> None:
        ttk.Label(parent, text="Exchangers", style="PL.Section.TLabel").pack(
            anchor="w"
        )
        self.equipment_search_var = tk.StringVar()
        search = ttk.Entry(parent, textvariable=self.equipment_search_var)
        search.pack(fill="x", pady=(6, 7))
        self.equipment_search_var.trace_add(
            "write", lambda *_args: self._refresh_equipment()
        )
        equipment_tree_frame = ttk.Frame(parent)
        equipment_tree_frame.pack(fill="both", expand=True)
        equipment_tree_frame.columnconfigure(0, weight=1)
        equipment_tree_frame.rowconfigure(0, weight=1)
        self.equipment_tree = ttk.Treeview(
            equipment_tree_frame,
            columns=("id", "status"),
            show="headings",
            selectmode="browse",
            height=12,
        )
        self.equipment_tree.heading("id", text="Equipment")
        self.equipment_tree.heading("status", text="Readiness")
        self.equipment_tree.column("id", width=120, anchor="w")
        self.equipment_tree.column("status", width=120, anchor="w")
        equipment_y = ttk.Scrollbar(
            equipment_tree_frame,
            orient="vertical",
            command=self.equipment_tree.yview,
        )
        equipment_x = ttk.Scrollbar(
            equipment_tree_frame,
            orient="horizontal",
            command=self.equipment_tree.xview,
        )
        self.equipment_tree.configure(
            yscrollcommand=equipment_y.set,
            xscrollcommand=equipment_x.set,
        )
        self.equipment_tree.grid(row=0, column=0, sticky="nsew")
        equipment_y.grid(row=0, column=1, sticky="ns")
        equipment_x.grid(row=1, column=0, sticky="ew")
        self.equipment_tree.bind(
            "<<TreeviewSelect>>", lambda _event: self._equipment_selected()
        )
        equipment_buttons = ttk.Frame(parent)
        equipment_buttons.pack(fill="x", pady=(8, 0))
        ttk.Button(
            equipment_buttons,
            text="New exchanger…",
            command=self._new_equipment,
        ).pack(side="left", fill="x", expand=True)
        self.remove_equipment_button = ttk.Button(
            equipment_buttons,
            text="Remove…",
            command=self._remove_equipment,
            state="disabled",
        )
        self.remove_equipment_button.pack(side="left", padx=(5, 0))
        self.restore_equipment_button = ttk.Button(
            parent,
            text="Restore removed…",
            command=self._restore_equipment,
            state="disabled",
        )
        self.restore_equipment_button.pack(fill="x", pady=(5, 0))
        import_buttons = ttk.Frame(parent)
        import_buttons.pack(fill="x", pady=(9, 0))
        self.import_equipment_button = ttk.Button(
            import_buttons,
            text="Import workbook…",
            command=self._import_equipment_workbook,
        )
        self.import_equipment_button.pack(fill="x")
        self.save_import_template_button = ttk.Button(
            import_buttons,
            text="Save workbook template…",
            command=self._save_equipment_import_template,
        )
        self.save_import_template_button.pack(fill="x", pady=(5, 0))
        self.import_workbook_note = ttk.Label(
            parent,
            text=(
                "Use the LENZ workbook template for new imports. One workbook "
                "can contain multiple exchanger sheets; each needs a complete hot or "
                "cold duty side. Review the import preview before saving."
            ),
            style="U.Muted.TLabel",
            wraplength=235,
        )
        self.import_workbook_note.pack(anchor="w", pady=(8, 0))

    def _build_analyze(self, parent: ttk.Frame) -> None:
        self.analyze_page = ScrollablePage(parent)
        self.analyze_page.pack(fill="both", expand=True)
        parent = self.analyze_page.content
        parent.columnconfigure(0, weight=1)
        self.selection_title = ttk.Label(
            parent, text="Select an exchanger", style="PL.Section.TLabel"
        )
        self.selection_title.grid(row=0, column=0, sticky="w")
        self.selection_detail = ttk.Label(
            parent, text="", style="U.Muted.TLabel", wraplength=1000
        )
        self.selection_detail.grid(row=1, column=0, sticky="ew", pady=(2, 10))

        controls = ttk.LabelFrame(parent, text="Analysis window", padding=10)
        controls.grid(row=2, column=0, sticky="ew")
        for column in range(4):
            controls.columnconfigure(column, weight=1 if column in (1, 3) else 0)
        now = datetime.now().replace(second=0, microsecond=0)
        first = now - timedelta(days=14)
        source = SOURCES["live"]
        if source.path is not None and source.path.is_file():
            repository = HistorianRepository(source)
            try:
                coverage_start, coverage_end, _ = repository.coverage()
            finally:
                repository.close()
            first = coverage_start or first
            now = coverage_end or now
        self.start_var = tk.StringVar(
            value=first.strftime("%Y-%m-%d %H:%M")
        )
        self.end_var = tk.StringVar(value=now.strftime("%Y-%m-%d %H:%M"))
        self.clean_date_var = tk.StringVar()

        ttk.Label(controls, text="Start").grid(row=0, column=0, sticky="w")
        start_controls = ttk.Frame(controls)
        start_controls.grid(row=0, column=1, sticky="ew", padx=(5, 12))
        start_controls.columnconfigure(0, weight=1)
        self.start_entry = ttk.Entry(
            start_controls,
            textvariable=self.start_var,
            width=20,
        )
        self.start_entry.grid(row=0, column=0, sticky="ew")
        self.start_picker_button = ttk.Button(
            start_controls,
            text="Pick…",
            command=lambda: self._pick_datetime(
                self.start_var,
                "Choose start date and time",
            ),
        )
        self.start_picker_button.grid(row=0, column=1, padx=(6, 0))

        ttk.Label(controls, text="End").grid(row=0, column=2, sticky="w")
        end_controls = ttk.Frame(controls)
        end_controls.grid(row=0, column=3, sticky="ew", padx=(5, 12))
        end_controls.columnconfigure(0, weight=1)
        self.end_entry = ttk.Entry(
            end_controls,
            textvariable=self.end_var,
            width=20,
        )
        self.end_entry.grid(row=0, column=0, sticky="ew")
        self.end_picker_button = ttk.Button(
            end_controls,
            text="Pick…",
            command=lambda: self._pick_datetime(
                self.end_var,
                "Choose end date and time",
            ),
        )
        self.end_picker_button.grid(row=0, column=1, padx=(6, 0))

        ttk.Label(controls, text="Cleaning date (optional)").grid(
            row=1, column=0, sticky="w", pady=(7, 0)
        )
        clean_controls = ttk.Frame(controls)
        clean_controls.grid(
            row=1,
            column=1,
            sticky="ew",
            padx=(5, 12),
            pady=(7, 0),
        )
        clean_controls.columnconfigure(0, weight=1)
        self.clean_date_entry = ttk.Entry(
            clean_controls,
            textvariable=self.clean_date_var,
            width=20,
        )
        self.clean_date_entry.grid(row=0, column=0, sticky="ew")
        self.clean_date_picker_button = ttk.Button(
            clean_controls,
            text="Pick…",
            command=lambda: self._pick_datetime(
                self.clean_date_var,
                "Choose cleaning date and time",
                remember_range=False,
            ),
        )
        self.clean_date_picker_button.grid(row=0, column=1, padx=(6, 0))

        self.start_entry.bind(
            "<FocusIn>",
            lambda _event: self._remember_time_range(),
        )
        self.end_entry.bind(
            "<FocusIn>",
            lambda _event: self._remember_time_range(),
        )

        quick_time = ttk.Frame(controls)
        quick_time.grid(
            row=2,
            column=0,
            columnspan=4,
            sticky="w",
            pady=(8, 0),
        )
        ttk.Label(quick_time, text="Quick range ending now:").pack(anchor="w")
        quick_actions = ttk.Frame(quick_time)
        quick_actions.pack(anchor="w", pady=(4, 0))
        self.last_hour_button = ttk.Button(
            quick_actions,
            text="1 hour",
            command=lambda: self._use_recent_range(timedelta(hours=1)),
        )
        self.last_hour_button.pack(side="left")
        self.last_8_hours_button = ttk.Button(
            quick_actions,
            text="8 hours",
            command=lambda: self._use_recent_range(timedelta(hours=8)),
        )
        self.last_8_hours_button.pack(side="left", padx=(5, 0))
        self.last_24_hours_button = ttk.Button(
            quick_actions,
            text="24 hours",
            command=lambda: self._use_recent_range(timedelta(hours=24)),
        )
        self.last_24_hours_button.pack(side="left", padx=(5, 0))
        self.last_7_days_button = ttk.Button(
            quick_actions,
            text="7 days",
            command=lambda: self._use_recent_range(timedelta(days=7)),
        )
        self.last_7_days_button.pack(side="left", padx=(5, 0))
        self.undo_time_button = ttk.Button(
            quick_actions,
            text="Undo time edit",
            command=self._restore_time_range,
        )
        self.undo_time_button.pack(side="left", padx=(10, 0))

        interval_row = ttk.Frame(controls)
        interval_row.grid(
            row=3,
            column=0,
            columnspan=4,
            sticky="w",
            pady=(8, 0),
        )
        self.trend_interval_combo = build_trend_interval_selector(
            interval_row,
            self.trend_interval_var,
            self._trend_interval_changed,
        )
        ttk.Label(
            interval_row,
            text=(
                "Choose a preset or type a value such as 10 minutes. "
                "Used by U-value trends and exported rows."
            ),
            style="U.Muted.TLabel",
        ).pack(side="left", padx=(8, 0))

        condition_row = ttk.Frame(controls)
        condition_row.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(8, 0))
        condition_row.columnconfigure(0, weight=1)
        condition_header = ttk.Frame(condition_row)
        condition_header.grid(row=0, column=0, columnspan=2, sticky="ew")
        ttk.Label(condition_header, text="Run conditions").pack(side="left")
        self.condition_count_var = tk.StringVar(value="None — all operating points")
        ttk.Label(
            condition_header,
            textvariable=self.condition_count_var,
            style="U.Muted.TLabel",
        ).pack(side="left", padx=(8, 0))
        condition_buttons = ttk.Frame(condition_row)
        condition_buttons.grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.add_condition_button = ttk.Button(
            condition_buttons,
            text="Add…",
            command=self._add_condition,
        )
        self.add_condition_button.pack(side="left")
        self.edit_condition_button = ttk.Button(
            condition_buttons,
            text="Edit selected…",
            command=self._edit_condition,
            state="disabled",
        )
        self.edit_condition_button.pack(side="left", padx=(4, 0))
        self.remove_condition_button = ttk.Button(
            condition_buttons,
            text="Remove selected",
            command=self._remove_condition,
            state="disabled",
        )
        self.remove_condition_button.pack(side="left", padx=(4, 0))
        self.clear_conditions_button = ttk.Button(
            condition_buttons,
            text="Clear all",
            command=self._clear_conditions,
            state="disabled",
        )
        self.clear_conditions_button.pack(side="left", padx=(4, 0))
        condition_list = ttk.Frame(condition_row)
        condition_list.grid(
            row=2,
            column=0,
            columnspan=2,
            sticky="nsew",
            pady=(4, 0),
        )
        condition_list.columnconfigure(0, weight=1)
        condition_list.rowconfigure(0, weight=1)
        self.condition_tree = ttk.Treeview(
            condition_list,
            columns=("tag", "operator", "value", "server", "map"),
            show="headings",
            selectmode="browse",
            height=1,
        )
        self._condition_tree_rows = 1
        self.bind("<Configure>", self._resize_condition_list, add="+")
        for column, label, width, stretch in (
            ("tag", "Tag", 170, True),
            ("operator", "Operator", 70, False),
            ("value", "Value", 90, False),
            ("server", "Server", 105, False),
            ("map", "Map", 120, False),
        ):
            self.condition_tree.heading(column, text=label)
            self.condition_tree.column(
                column,
                width=width,
                minwidth=55,
                stretch=stretch,
                anchor="w",
            )
        self.condition_tree.grid(row=0, column=0, sticky="nsew")
        condition_scroll = ttk.Scrollbar(
            condition_list,
            orient="vertical",
            command=self.condition_tree.yview,
        )
        condition_scroll.grid(row=0, column=1, sticky="ns")
        condition_horizontal = ttk.Scrollbar(
            condition_list,
            orient="horizontal",
            command=self.condition_tree.xview,
        )
        condition_horizontal.grid(row=1, column=0, sticky="ew")
        self.condition_tree.configure(
            yscrollcommand=condition_scroll.set,
            xscrollcommand=condition_horizontal.set,
        )
        self.condition_tree.bind(
            "<<TreeviewSelect>>",
            lambda _event: self._condition_selection_changed(),
        )
        self.condition_tree.bind(
            "<Double-Button-1>",
            lambda _event: self._edit_condition(),
        )

        preset_buttons = ttk.Frame(condition_row)
        preset_buttons.grid(
            row=3,
            column=0,
            columnspan=2,
            sticky="ew",
            pady=(7, 0),
        )
        preset_buttons.columnconfigure(1, weight=1)
        ttk.Label(preset_buttons, text="Saved configuration").grid(
            row=0,
            column=0,
            sticky="w",
            padx=(0, 7),
        )
        self.saved_config_var = tk.StringVar(value=NO_SAVED_CONFIG_LABEL)
        self.saved_config_combo = ttk.Combobox(
            preset_buttons,
            textvariable=self.saved_config_var,
            state="readonly",
            width=22,
        )
        self.saved_config_combo.grid(row=0, column=1, sticky="ew", padx=(0, 6))
        self.saved_config_combo.bind(
            "<<ComboboxSelected>>",
            self._saved_analysis_config_selection_changed,
        )
        preset_actions = ttk.Frame(preset_buttons)
        preset_actions.grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        self.load_analysis_config_button = ttk.Button(
            preset_actions,
            text="Load",
            command=self._load_analysis_config,
        )
        self.load_analysis_config_button.grid(row=0, column=0, padx=(0, 5))
        self.save_analysis_config_button = ttk.Button(
            preset_actions,
            text="Save as…",
            command=self._save_analysis_config,
        )
        self.save_analysis_config_button.grid(row=0, column=1, padx=(0, 5))
        self.update_analysis_config_button = ttk.Button(
            preset_actions,
            text="Update",
            command=self._update_analysis_config,
        )
        self.update_analysis_config_button.grid(row=0, column=2, padx=(0, 5))
        self.delete_analysis_config_button = ttk.Button(
            preset_actions,
            text="Delete",
            command=self._delete_analysis_config,
            style="PL.Danger.TButton",
        )
        self.delete_analysis_config_button.grid(row=0, column=3)

        self.status_var = tk.StringVar(
            value="Choose an exchanger and analysis window."
        )
        self.analysis_footer = ttk.Frame(parent)
        self.analysis_footer.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(
            self.analysis_footer,
            textvariable=self.status_var,
            style="U.Muted.TLabel",
        ).pack(side="left", fill="x", expand=True)
        ttk.Button(
            self.analysis_footer,
            text="Open Trends",
            command=lambda: self.notebook.select(self.trends_tab),
        ).pack(side="right", padx=(8, 0))
        ttk.Button(
            self.analysis_footer,
            text="U Reference Learning",
            command=lambda: self.notebook.select(self.learning_tab),
        ).pack(side="right")

        self.analysis_actions = ttk.Frame(parent)
        self.analysis_actions.grid(row=4, column=0, sticky="e", pady=(10, 0))
        self.run_button = ttk.Button(
            self.analysis_actions,
            text="Analyze U",
            style="PL.Primary.TButton",
            command=self._run,
        )
        self.run_button.pack(side="left")
        self.cancel_run_button = ttk.Button(
            self.analysis_actions,
            text="Cancel",
            command=self._cancel_run,
            state="disabled",
        )
        self.cancel_run_button.pack(side="left", padx=(6, 0))
        self.export_button = ttk.Button(
            self.analysis_actions,
            text="Export CSV…",
            command=self._export,
            state="disabled",
        )
        self.export_button.pack(side="left", padx=(6, 0))

    def _build_trends(self, parent: ttk.Frame) -> None:
        self.trends_page = ScrollablePage(parent, minimum_content_width=680)
        self.trends_page.pack(fill="both", expand=True)
        parent = self.trends_page.content
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(3, weight=1)
        self.trend_equipment_var = tk.StringVar(value="Select an exchanger")
        ttk.Label(
            parent,
            textvariable=self.trend_equipment_var,
            font=("Segoe UI", 15, "bold"),
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(
            parent,
            text="Calculated U-value and duty-mismatch trends",
            style="U.Muted.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=(2, 8))
        chart_visibility = ttk.Frame(parent)
        chart_visibility.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        chart_actions = ttk.Frame(chart_visibility)
        chart_actions.pack(anchor="w")
        ttk.Label(chart_actions, text="Show charts:").pack(side="left")
        self.show_u_chart_var = tk.BooleanVar(value=True)
        self.show_balance_chart_var = tk.BooleanVar(value=True)
        self.show_u_chart_button = ttk.Checkbutton(
            chart_actions,
            text="U-value",
            variable=self.show_u_chart_var,
            command=lambda: self._trend_visibility_changed("u"),
        )
        self.show_u_chart_button.pack(side="left", padx=(8, 0))
        self.show_balance_chart_button = ttk.Checkbutton(
            chart_actions,
            text="Duty mismatch",
            variable=self.show_balance_chart_var,
            command=lambda: self._trend_visibility_changed("balance"),
        )
        self.show_balance_chart_button.pack(side="left", padx=(8, 0))
        self.show_chart_legends_button = ttk.Checkbutton(
            chart_actions,
            text="Show legends",
            variable=self.show_chart_legends_var,
            command=self._chart_legend_visibility_changed,
        )
        self.show_chart_legends_button.pack(side="left", padx=(16, 0))
        ttk.Button(
            chart_actions,
            text="Open Duty Reconciliation",
            command=lambda: self.notebook.select(self.reconciliation_tab),
        ).pack(side="left", padx=(16, 0))
        self.customize_trends_button = ttk.Button(
            chart_actions,
            text="Customize charts...",
            command=self._open_custom_charts,
            state="disabled",
        )
        self.customize_trends_button.pack(side="left", padx=(8, 0))
        trend_options = ttk.Frame(chart_visibility)
        trend_options.pack(anchor="w", pady=(5, 0))
        self.show_rolling_average_check = ttk.Checkbutton(
            trend_options,
            text="Show rolling average",
            variable=self.show_rolling_average_var,
            command=self._trend_display_changed,
        )
        self.show_rolling_average_check.pack(side="left")
        ttk.Label(trend_options, text="Window").pack(
            side="left",
            padx=(12, 5),
        )
        self.rolling_average_spinbox = ttk.Spinbox(
            trend_options,
            from_=2,
            to=500,
            width=7,
            textvariable=self.rolling_average_samples_var,
            command=self._trend_display_changed,
        )
        self.rolling_average_spinbox.pack(side="left")
        self.rolling_average_spinbox.bind(
            "<Return>",
            lambda _event: self._trend_display_changed(),
        )
        self.rolling_average_spinbox.bind(
            "<FocusOut>",
            lambda _event: self._trend_display_changed(),
        )
        ttk.Label(
            trend_options,
            text="samples (trailing)",
            style="U.Muted.TLabel",
        ).pack(side="left", padx=(5, 0))
        ttk.Checkbutton(
            trend_options,
            text="Connect across missing periods",
            variable=self.connect_discontinuities_var,
            command=self._trend_display_changed,
        ).pack(side="left", padx=(16, 0))
        plot_frame = ttk.Frame(parent)
        plot_frame.grid(row=3, column=0, sticky="nsew")
        self.figure = Figure(figsize=(10, 5.6), dpi=100, constrained_layout=True)
        self.trend_grid = self.figure.add_gridspec(2, 1)
        self.u_axis = self.figure.add_subplot(self.trend_grid[0, 0])
        self.balance_axis = self.figure.add_subplot(
            self.trend_grid[1, 0],
            sharex=self.u_axis,
        )
        self._trend_chart_title = "U-value trend"
        self.canvas = FigureCanvasTkAgg(self.figure, master=plot_frame)
        self.canvas.draw()
        self.trend_toolbar = NavigationToolbar2Tk(
            self.canvas,
            plot_frame,
            pack_toolbar=False,
        )
        self.trend_toolbar.update()
        trend_help = ttk.Label(
            plot_frame,
            text=(
                f"{HOVER_HELP} Dashed and dotted lines are references or "
                "review thresholds—not calculation errors."
            ),
            style="U.Muted.TLabel",
            wraplength=620,
            justify="left",
        )
        trend_help.pack(side="bottom", fill="x", pady=(2, 0))
        self.trend_toolbar.pack(side="bottom", fill="x")
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.value_inspector = MatplotlibValueInspector(
            self.canvas,
            self.figure,
        )
        ttk.Label(
            parent,
            textvariable=self.status_var,
            style="U.Muted.TLabel",
            wraplength=660,
            justify="left",
        ).grid(row=4, column=0, sticky="ew", pady=(6, 0))
        self.metrics_frame = ttk.Frame(parent)
        self.metrics_frame.grid(row=5, column=0, sticky="ew", pady=(8, 0))
        self.metric_vars: dict[str, tk.StringVar] = {}
        for column, (key, label) in enumerate(
            (
                ("median", "Median U"),
                ("clean", "% of clean U"),
                ("improvement", "After cleaning"),
                ("balance", "Median duty mismatch"),
                ("samples", "Valid points"),
            )
        ):
            card = ttk.LabelFrame(
                self.metrics_frame,
                text=label,
                padding=(10, 6),
            )
            card.grid(row=0, column=column, sticky="ew", padx=(0, 7))
            self.metrics_frame.columnconfigure(column, weight=1)
            variable = tk.StringVar(value="—")
            self.metric_vars[key] = variable
            ttk.Label(card, textvariable=variable, style="U.Metric.TLabel").pack(
                anchor="w"
            )

    def _build_duty_reconciliation(self, parent: ttk.Frame) -> None:
        self.reconciliation_page = ScrollablePage(
            parent,
            minimum_content_width=680,
        )
        self.reconciliation_page.pack(fill="both", expand=True)
        content = self.reconciliation_page.content
        content.columnconfigure(0, weight=1)

        self.duty_equipment_var = tk.StringVar(value="No analysis results")
        ttk.Label(
            content,
            textvariable=self.duty_equipment_var,
            font=("Segoe UI", 15, "bold"),
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(
            content,
            text=(
                "Hot-side and cold-side duty calculations for the visible "
                "Trends window"
            ),
            style="U.Muted.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=(2, 8))

        status = ttk.LabelFrame(
            content,
            text="Reconciliation status",
            padding=10,
        )
        status.grid(row=2, column=0, sticky="ew")
        status.columnconfigure(0, weight=1)
        self.duty_status_var = tk.StringVar(
            value="Run an analysis to compare the two duty calculations."
        )
        self.duty_status_detail_var = tk.StringVar(value="")
        self.duty_window_var = tk.StringVar(value="Visible data: —")
        ttk.Label(
            status,
            textvariable=self.duty_status_var,
            font=("Segoe UI", 11, "bold"),
            wraplength=920,
            justify="left",
        ).grid(row=0, column=0, sticky="ew")
        ttk.Label(
            status,
            textvariable=self.duty_status_detail_var,
            style="U.Muted.TLabel",
            wraplength=920,
            justify="left",
        ).grid(row=1, column=0, sticky="ew", pady=(3, 0))
        ttk.Label(
            status,
            textvariable=self.duty_window_var,
            style="U.Muted.TLabel",
        ).grid(row=2, column=0, sticky="w", pady=(5, 0))

        comparison = ttk.LabelFrame(
            content,
            text="Median duty comparison",
            padding=10,
        )
        comparison.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        comparison.columnconfigure(1, weight=1)
        style = ttk.Style(self)
        style.configure(
            "U.Hot.Horizontal.TProgressbar",
            background="#348aa7",
            troughcolor="#e7eef2",
        )
        style.configure(
            "U.Cold.Horizontal.TProgressbar",
            background="#e07a3f",
            troughcolor="#e7eef2",
        )
        self.duty_bar_vars: dict[str, tk.DoubleVar] = {}
        self.duty_bar_value_vars: dict[str, tk.StringVar] = {}
        self.duty_bars: dict[str, ttk.Progressbar] = {}
        for row, (side, label, bar_style) in enumerate(
            (
                ("hot", "Hot side", "U.Hot.Horizontal.TProgressbar"),
                ("cold", "Cold side", "U.Cold.Horizontal.TProgressbar"),
            )
        ):
            ttk.Label(comparison, text=label).grid(
                row=row,
                column=0,
                sticky="w",
                padx=(0, 10),
                pady=3,
            )
            bar_variable = tk.DoubleVar(value=0.0)
            value_variable = tk.StringVar(value="—")
            self.duty_bar_vars[side] = bar_variable
            self.duty_bar_value_vars[side] = value_variable
            bar = ttk.Progressbar(
                comparison,
                orient="horizontal",
                mode="determinate",
                maximum=1.0,
                variable=bar_variable,
                style=bar_style,
            )
            self.duty_bars[side] = bar
            bar.grid(row=row, column=1, sticky="ew", pady=3)
            ttk.Label(
                comparison,
                textvariable=value_variable,
                width=22,
                anchor="e",
            ).grid(row=row, column=2, sticky="e", padx=(10, 0), pady=3)

        breakdown = ttk.LabelFrame(
            content,
            text="Equation breakdown",
            padding=10,
        )
        breakdown.grid(row=4, column=0, sticky="ew", pady=(10, 0))
        breakdown.columnconfigure(0, weight=1)
        self.hot_duty_tags_var = tk.StringVar(value="Hot inputs: —")
        self.cold_duty_tags_var = tk.StringVar(value="Cold inputs: —")
        ttk.Label(
            breakdown,
            textvariable=self.hot_duty_tags_var,
            style="U.Muted.TLabel",
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(
            breakdown,
            textvariable=self.cold_duty_tags_var,
            style="U.Muted.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=(2, 7))

        table_frame = ttk.Frame(breakdown)
        table_frame.grid(row=2, column=0, sticky="ew")
        table_frame.columnconfigure(0, weight=1)
        self.duty_breakdown_tree = ttk.Treeview(
            table_frame,
            columns=("side", "flow", "delta_t", "cp", "duty", "side_u"),
            show="headings",
            height=2,
        )
        headings = (
            ("side", "Side", 75, "w"),
            ("flow", "Mass flow (lb/hr)", 145, "e"),
            ("delta_t", "ΔT (°F)", 90, "e"),
            ("cp", "Cp", 95, "e"),
            ("duty", "Duty (Btu/hr)", 145, "e"),
            ("side_u", "Side U", 105, "e"),
        )
        for key, label, width, anchor in headings:
            self.duty_breakdown_tree.heading(key, text=label)
            self.duty_breakdown_tree.column(
                key,
                width=width,
                minwidth=width,
                anchor=anchor,
            )
        duty_x = ttk.Scrollbar(
            table_frame,
            orient="horizontal",
            command=self.duty_breakdown_tree.xview,
        )
        self.duty_breakdown_tree.configure(xscrollcommand=duty_x.set)
        self.duty_breakdown_tree.grid(row=0, column=0, sticky="ew")
        duty_x.grid(row=1, column=0, sticky="ew")
        ttk.Label(
            breakdown,
            text=(
                "Duty = |mass flow × Cp × (inlet temperature − outlet "
                "temperature)|. Each displayed value is the median of its "
                "available points, so rounded factors may not multiply to the "
                "displayed median duty exactly."
            ),
            style="U.Muted.TLabel",
            wraplength=920,
            justify="left",
        ).grid(row=3, column=0, sticky="ew", pady=(7, 0))

        self._duty_draw_event_id = self.canvas.mpl_connect(
            "draw_event",
            self._trend_canvas_drawn,
        )
        self._clear_duty_reconciliation()

    @staticmethod
    def _duty_tag_name(item: Mapping[str, Any], role: str) -> str:
        tags = item.get("tags", {})
        binding = tags.get(role, {}) if isinstance(tags, Mapping) else {}
        if isinstance(binding, Mapping):
            return str(binding.get("tag") or "—")
        return str(binding or "—")

    def _set_duty_tag_labels(self, item: Mapping[str, Any] | None) -> None:
        if item is None:
            self.hot_duty_tags_var.set("Hot inputs: —")
            self.cold_duty_tags_var.set("Cold inputs: —")
            return
        self.hot_duty_tags_var.set(
            "Hot inputs: flow "
            f"{self._duty_tag_name(item, 'hot_flow')} · temperatures "
            f"{self._duty_tag_name(item, 'hot_temp_in')} → "
            f"{self._duty_tag_name(item, 'hot_temp_out')}"
        )
        self.cold_duty_tags_var.set(
            "Cold inputs: flow "
            f"{self._duty_tag_name(item, 'cold_flow')} · temperatures "
            f"{self._duty_tag_name(item, 'cold_temp_in')} → "
            f"{self._duty_tag_name(item, 'cold_temp_out')}"
        )

    def _clear_duty_reconciliation(self) -> None:
        self.duty_equipment_var.set("No analysis results")
        self.duty_status_var.set(
            "Run an analysis to compare the two duty calculations."
        )
        self.duty_status_detail_var.set("")
        self.duty_window_var.set("Visible data: —")
        self._set_duty_tag_labels(None)
        for side in ("hot", "cold"):
            self.duty_bar_vars[side].set(0.0)
            self.duty_bar_value_vars[side].set("—")
            self.duty_bars[side].configure(maximum=1.0)
        self.duty_breakdown_tree.delete(
            *self.duty_breakdown_tree.get_children()
        )

    def _visible_duty_samples(self) -> tuple[UValueSample, ...]:
        if not self.last_samples:
            return ()
        if not self.u_axis.has_data():
            return self.last_samples
        try:
            left, right = sorted(self.u_axis.get_xlim())
            return tuple(
                sample
                for sample in self.last_samples
                if left <= mdates.date2num(sample.timestamp) <= right
            )
        except (TypeError, ValueError, OverflowError):
            return self.last_samples

    def _trend_canvas_drawn(self, _event: object) -> None:
        if self._duty_reconciliation_after_id is not None:
            return
        try:
            self._duty_reconciliation_after_id = self.after_idle(
                self._apply_scheduled_duty_reconciliation
            )
        except tk.TclError:
            pass

    def _apply_scheduled_duty_reconciliation(self) -> None:
        self._duty_reconciliation_after_id = None
        self._update_duty_reconciliation()

    def _update_duty_reconciliation(
        self,
        *,
        item: Mapping[str, Any] | None = None,
        samples: Sequence[UValueSample] | None = None,
    ) -> None:
        item = self.last_analysis_item if item is None else item
        if item is None:
            self._clear_duty_reconciliation()
            return
        visible_samples = (
            self._visible_duty_samples()
            if samples is None
            else tuple(samples)
        )
        area = item.get("area_ft2")
        summary = summarize_duty_reconciliation(
            visible_samples,
            area_ft2=area,
        )
        self._show_duty_reconciliation(item, visible_samples, summary)

    def _show_duty_reconciliation(
        self,
        item: Mapping[str, Any],
        samples: Sequence[UValueSample],
        summary: DutyReconciliationSummary,
    ) -> None:
        service = str(item.get("service") or "").strip()
        equipment_label = str(item.get("id") or "Selected exchanger")
        if service:
            equipment_label += f" — {service}"
        self.duty_equipment_var.set(equipment_label)
        self._set_duty_tag_labels(item)

        if samples:
            start = min(sample.timestamp for sample in samples)
            end = max(sample.timestamp for sample in samples)
            self.duty_window_var.set(
                f"Visible data: {start:%Y-%m-%d %H:%M} to "
                f"{end:%Y-%m-%d %H:%M} · {len(samples):,} valid points"
            )
        else:
            self.duty_window_var.set("Visible data: no valid points")

        hot_duty = summary.hot_duty_btu_hr
        cold_duty = summary.cold_duty_btu_hr
        if hot_duty is not None and cold_duty is not None:
            if math.isclose(hot_duty, cold_duty, rel_tol=0.005, abs_tol=1.0):
                direction = "Hot-side and cold-side calculations are aligned."
            elif hot_duty > cold_duty:
                direction = "Hot-side calculation is higher."
            else:
                direction = "Cold-side calculation is higher."
            mismatch = (
                "—"
                if summary.median_mismatch_pct is None
                else f"{summary.median_mismatch_pct:.1f}%"
            )
            self.duty_status_var.set(f"{direction} Median mismatch: {mismatch}")
            self.duty_status_detail_var.set(
                "Measurement cause is not determined by the duty balance. "
                "Compare flow, ΔT, Cp, and tag assignments below to locate "
                "the most likely source."
            )
        elif hot_duty is not None:
            self.duty_status_var.set("Only the hot-side duty is available.")
            self.duty_status_detail_var.set(
                "A mismatch cannot be calculated until the cold-side duty "
                "inputs are valid."
            )
        elif cold_duty is not None:
            self.duty_status_var.set("Only the cold-side duty is available.")
            self.duty_status_detail_var.set(
                "A mismatch cannot be calculated until the hot-side duty "
                "inputs are valid."
            )
        else:
            self.duty_status_var.set(
                "No side-duty values are available in the visible window."
            )
            self.duty_status_detail_var.set(
                "Run an analysis or reset the Trends zoom to include valid points."
            )

        maximum = max(
            (value for value in (hot_duty, cold_duty) if value is not None),
            default=1.0,
        )
        maximum = max(maximum, 1.0)
        for side, value in (("hot", hot_duty), ("cold", cold_duty)):
            self.duty_bars[side].configure(maximum=maximum)
            self.duty_bar_vars[side].set(0.0 if value is None else value)
            self.duty_bar_value_vars[side].set(
                "—" if value is None else f"{value:,.0f} Btu/hr"
            )

        self.duty_breakdown_tree.delete(
            *self.duty_breakdown_tree.get_children()
        )
        for side, flow, delta_t, cp, duty, side_u in (
            (
                "Hot",
                summary.hot_mass_flow_lb_hr,
                summary.hot_delta_t_f,
                summary.hot_cp,
                summary.hot_duty_btu_hr,
                summary.hot_side_u,
            ),
            (
                "Cold",
                summary.cold_mass_flow_lb_hr,
                summary.cold_delta_t_f,
                summary.cold_cp,
                summary.cold_duty_btu_hr,
                summary.cold_side_u,
            ),
        ):
            self.duty_breakdown_tree.insert(
                "",
                "end",
                values=(
                    side,
                    _fmt(flow, 0),
                    _fmt(delta_t, 2),
                    _fmt(cp, 4),
                    _fmt(duty, 0),
                    _fmt(side_u, 2),
                ),
            )

    def _build_learning(self, parent: ttk.Frame) -> None:
        self.learning_page = ScrollablePage(parent)
        self.learning_page.pack(fill="both", expand=True)
        parent = self.learning_page.content
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(1, weight=1)
        profile = ttk.LabelFrame(
            parent,
            text="Condition-aware U reference profile",
            padding=9,
        )
        profile.grid(row=0, column=0, sticky="ew")
        profile.columnconfigure(0, weight=1)
        self.learning_profile_var = tk.StringVar(value="No exchanger selected")
        self.learning_conditions_var = tk.StringVar(value="No run conditions")
        ttk.Label(
            profile,
            textvariable=self.learning_profile_var,
            font=("Segoe UI", 11, "bold"),
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(
            profile,
            textvariable=self.learning_conditions_var,
            style="U.Muted.TLabel",
            wraplength=940,
        ).grid(row=1, column=0, sticky="ew", pady=(2, 0))
        ttk.Button(
            profile,
            text="Use current Analyze conditions",
            command=self._refresh_learning_profile,
        ).grid(row=1, column=1, sticky="e", padx=(10, 0))
        ttk.Button(
            profile,
            text="Rename profile…",
            command=self._rename_learning_profile,
        ).grid(row=0, column=1, sticky="e", padx=(10, 0))

        ttk.Label(
            profile,
            text=(
                "These Clean/Dirty U references affect LENZ analysis only. "
                "LENZ never writes them to Aspen or any control system."
            ),
            style="U.Muted.TLabel",
            wraplength=940,
        ).grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))

        self.learning_notebook = ttk.Notebook(parent)
        self.learning_notebook.grid(
            row=1,
            column=0,
            sticky="nsew",
            pady=(9, 0),
        )
        self.learning_evidence_tab = ttk.Frame(
            self.learning_notebook,
            padding=6,
        )
        self.learning_history_tab = ttk.Frame(
            self.learning_notebook,
            padding=6,
        )
        self.learning_notebook.add(
            self.learning_evidence_tab,
            text="Cleaning evidence",
        )
        self.learning_notebook.add(
            self.learning_history_tab,
            text="Reference decision",
        )
        self.learning_evidence_tab.columnconfigure(0, weight=1)
        self.learning_evidence_tab.rowconfigure(0, weight=1)
        self.learning_history_tab.columnconfigure(0, weight=1)
        self.learning_history_tab.rowconfigure(0, weight=1)

        panes = ttk.Panedwindow(
            self.learning_evidence_tab,
            orient="vertical",
        )
        panes.grid(row=0, column=0, sticky="nsew")
        events_frame = ttk.LabelFrame(
            panes,
            text="Exchanger cleaning events",
            padding=8,
        )
        evidence_frame = ttk.LabelFrame(
            panes,
            text="Selected-event evidence",
            padding=8,
        )
        panes.add(events_frame, weight=2)
        panes.add(evidence_frame, weight=3)

        events_frame.columnconfigure(0, weight=1)
        events_frame.rowconfigure(0, weight=1)
        self.learning_event_tree = ttk.Treeview(
            events_frame,
            columns=("timestamp", "type", "included", "status"),
            show="headings",
            selectmode="browse",
            height=10,
        )
        for column, label, width in (
            ("timestamp", "Cleaning date/time", 155),
            ("type", "Type", 110),
            ("included", "Included", 70),
            ("status", "Evidence", 100),
        ):
            self.learning_event_tree.heading(column, text=label)
            self.learning_event_tree.column(column, width=width, anchor="w")
        self.learning_event_tree.grid(row=0, column=0, sticky="nsew")
        event_scroll = ttk.Scrollbar(
            events_frame,
            orient="vertical",
            command=self.learning_event_tree.yview,
        )
        event_scroll.grid(row=0, column=1, sticky="ns")
        event_horizontal = ttk.Scrollbar(
            events_frame,
            orient="horizontal",
            command=self.learning_event_tree.xview,
        )
        event_horizontal.grid(row=1, column=0, sticky="ew")
        self.learning_event_tree.configure(
            yscrollcommand=event_scroll.set,
            xscrollcommand=event_horizontal.set,
        )
        self.learning_event_tree.bind(
            "<<TreeviewSelect>>",
            lambda _event: self._learning_event_selected(),
        )
        event_buttons = ttk.Frame(events_frame)
        event_buttons.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(7, 0))
        ttk.Button(
            event_buttons,
            text="Add…",
            command=self._add_learning_event,
        ).pack(side="left")
        self.edit_learning_event_button = ttk.Button(
            event_buttons,
            text="Edit…",
            command=self._edit_learning_event,
            state="disabled",
        )
        self.edit_learning_event_button.pack(side="left", padx=(4, 0))
        self.archive_learning_event_button = ttk.Button(
            event_buttons,
            text="Archive",
            command=self._archive_learning_event,
            state="disabled",
        )
        self.archive_learning_event_button.pack(side="left", padx=(4, 0))
        self.include_learning_event_button = ttk.Button(
            event_buttons,
            text="Exclude",
            command=self._toggle_learning_event,
            state="disabled",
        )
        self.include_learning_event_button.pack(side="left", padx=(4, 0))

        evidence_frame.columnconfigure(1, weight=1)
        self.learning_range_vars = {
            "dirty_start": tk.StringVar(),
            "dirty_end": tk.StringVar(),
            "clean_start": tk.StringVar(),
            "clean_end": tk.StringVar(),
        }
        for row, (label, key) in enumerate(
            (
                ("Dirty evidence start", "dirty_start"),
                ("Dirty evidence end", "dirty_end"),
                ("Clean evidence start", "clean_start"),
                ("Clean evidence end", "clean_end"),
            )
        ):
            ttk.Label(evidence_frame, text=label).grid(
                row=row, column=0, sticky="w", pady=2
            )
            controls = ttk.Frame(evidence_frame)
            controls.grid(row=row, column=1, sticky="ew", pady=2, padx=(8, 0))
            controls.columnconfigure(0, weight=1)
            ttk.Entry(
                controls,
                textvariable=self.learning_range_vars[key],
                width=23,
            ).grid(row=0, column=0, sticky="ew")
            ttk.Button(
                controls,
                text="Pick…",
                command=lambda variable=self.learning_range_vars[key], title=label: self._pick_learning_range(
                    variable, title
                ),
            ).grid(row=0, column=1, padx=(5, 0))

        self.learning_stats_vars: dict[str, tk.StringVar] = {}
        stats = ttk.Frame(evidence_frame)
        stats.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        stats.columnconfigure(1, weight=1)
        stats.columnconfigure(2, weight=1)
        ttk.Label(stats, text="Statistic", font=("Segoe UI", 9, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(stats, text="Dirty", font=("Segoe UI", 9, "bold")).grid(
            row=0, column=1, sticky="w", padx=(8, 0)
        )
        ttk.Label(stats, text="Clean", font=("Segoe UI", 9, "bold")).grid(
            row=0, column=2, sticky="w", padx=(8, 0)
        )
        for row, (key, label) in enumerate(
            (
                ("count", "Valid points"),
                ("median", "Median U"),
                ("average", "Average U"),
                ("minimum", "Minimum U"),
                ("maximum", "Maximum U"),
                ("mad", "Median absolute deviation"),
                ("median_duty_mismatch_pct", "Median duty mismatch"),
            ),
            start=1,
        ):
            ttk.Label(stats, text=label).grid(row=row, column=0, sticky="w", pady=1)
            for column, side in ((1, "dirty"), (2, "clean")):
                variable = tk.StringVar(value="—")
                self.learning_stats_vars[f"{side}_{key}"] = variable
                ttk.Label(stats, textvariable=variable).grid(
                    row=row, column=column, sticky="w", padx=(8, 0), pady=1
                )
        evidence_buttons = ttk.Frame(evidence_frame)
        evidence_buttons.grid(
            row=5, column=0, columnspan=2, sticky="ew", pady=(9, 0)
        )
        self.recalculate_learning_button = ttk.Button(
            evidence_buttons,
            text="Recalculate selected",
            command=lambda: self._start_learning_calculation(force=True),
            state="disabled",
        )
        self.recalculate_learning_button.pack(side="left")
        self.recalculate_all_learning_button = ttk.Button(
            evidence_buttons,
            text="Update all",
            command=self._start_learning_all,
            state="disabled",
        )
        self.recalculate_all_learning_button.pack(side="left", padx=(5, 0))
        ttk.Label(
            evidence_frame,
            text=(
                "Run Analyze U with a cleaning date to prefill these ranges. "
                "Date-only events exclude the entire cleaning date. "
                "Dirty uses analysis start → cleaning; Clean uses cleaning → analysis end."
            ),
            style="U.Muted.TLabel",
            wraplength=530,
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(7, 0))

        recommendation = ttk.LabelFrame(
            self.learning_history_tab,
            text="Clean/Dirty U references for this condition profile",
            padding=9,
        )
        recommendation.grid(row=0, column=0, sticky="nsew")
        recommendation.columnconfigure(0, weight=1)
        recommendation.rowconfigure(1, weight=0)
        self.learning_suggestion_var = tk.StringVar(value="No calculated candidate")
        self.learning_eligibility_var = tk.StringVar(value="Insufficient data")
        self.learning_previous_var = tk.StringVar(value="Previous: —")
        self.learning_applied_var = tk.StringVar(
            value="LENZ references: exchanger defaults"
        )
        decision_cards = ttk.Frame(recommendation)
        decision_cards.grid(row=0, column=0, sticky="ew")
        decision_cards.columnconfigure(0, weight=1)
        decision_cards.columnconfigure(1, weight=1)
        current_card = ttk.LabelFrame(
            decision_cards,
            text="Currently used in LENZ",
            padding=9,
        )
        current_card.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        ttk.Label(
            current_card,
            textvariable=self.learning_applied_var,
            font=("Segoe UI", 11, "bold"),
            wraplength=410,
        ).pack(anchor="w")
        ttk.Label(
            current_card,
            text="These values affect LENZ calculations only.",
            style="U.Muted.TLabel",
        ).pack(anchor="w", pady=(4, 0))
        suggestion_card = ttk.LabelFrame(
            decision_cards,
            text="Suggested update",
            padding=9,
        )
        suggestion_card.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
        ttk.Label(
            suggestion_card,
            textvariable=self.learning_suggestion_var,
            font=("Segoe UI", 11, "bold"),
            wraplength=410,
        ).pack(anchor="w")
        ttk.Label(
            suggestion_card,
            textvariable=self.learning_eligibility_var,
            style="U.Muted.TLabel",
            wraplength=410,
            justify="left",
        ).pack(anchor="w", pady=(4, 0))
        self.apply_learning_button = ttk.Button(
            suggestion_card,
            text="Use suggested values",
            command=self._apply_learning_setpoints,
            state="disabled",
        )
        self.apply_learning_button.pack(anchor="w", pady=(8, 0))
        history_frame = ttk.LabelFrame(
            recommendation,
            text="Implementation history (applied values only)",
            padding=8,
        )
        history_frame.grid(
            row=1, column=0, sticky="nsew", pady=(9, 0)
        )
        history_frame.columnconfigure(0, weight=2)
        history_frame.columnconfigure(1, weight=3)
        history_frame.rowconfigure(0, weight=1)
        self.learning_history_tree = ttk.Treeview(
            history_frame,
            columns=("time", "clean", "dirty"),
            show="headings",
            height=5,
        )
        for column, label, width in (
            ("time", "Applied", 120),
            ("clean", "Clean U", 75),
            ("dirty", "Dirty U", 75),
        ):
            self.learning_history_tree.heading(column, text=label)
            self.learning_history_tree.column(column, width=width, anchor="w")
        self.learning_history_tree.grid(row=0, column=0, sticky="nsew")
        learning_history_x = ttk.Scrollbar(
            history_frame,
            orient="horizontal",
            command=self.learning_history_tree.xview,
        )
        learning_history_x.grid(row=1, column=0, sticky="ew")
        self.learning_history_tree.configure(
            xscrollcommand=learning_history_x.set,
        )
        chart_frame = ttk.Frame(history_frame)
        chart_frame.grid(
            row=0,
            column=1,
            rowspan=2,
            sticky="nsew",
            padx=(10, 0),
        )
        chart_actions = ttk.Frame(chart_frame)
        chart_actions.pack(side="top", fill="x")
        self.learning_clean_visibility_button = ttk.Checkbutton(
            chart_actions,
            text="Clean U",
            variable=self.learning_show_clean_var,
            command=self._learning_chart_visibility_changed,
        )
        self.learning_clean_visibility_button.pack(side="left")
        self.learning_dirty_visibility_button = ttk.Checkbutton(
            chart_actions,
            text="Dirty U",
            variable=self.learning_show_dirty_var,
            command=self._learning_chart_visibility_changed,
        )
        self.learning_dirty_visibility_button.pack(side="left", padx=(5, 0))
        self.learning_history_legend_button = ttk.Checkbutton(
            chart_actions,
            text="Legends",
            variable=self.show_chart_legends_var,
            command=self._chart_legend_visibility_changed,
        )
        self.learning_history_legend_button.pack(side="left", padx=(5, 0))
        self.learning_customize_button = ttk.Button(
            chart_actions,
            text="Customize...",
            command=self._open_learning_custom_chart,
            state="disabled",
        )
        self.learning_customize_button.pack(side="left", padx=(8, 0))
        self.learning_export_button = ttk.Button(
            chart_actions,
            text="Export history CSV...",
            command=self._export_learning_history_csv,
            state="disabled",
        )
        self.learning_export_button.pack(side="left", padx=(5, 0))
        self.learning_history_figure = Figure(
            figsize=(8.0, 2.1),
            dpi=100,
            constrained_layout=True,
        )
        self.learning_history_axis = self.learning_history_figure.add_subplot(111)
        self.learning_history_canvas = FigureCanvasTkAgg(
            self.learning_history_figure,
            master=chart_frame,
        )
        self.learning_history_canvas.draw()
        self.learning_history_toolbar = NavigationToolbar2Tk(
            self.learning_history_canvas,
            chart_frame,
            pack_toolbar=False,
        )
        self.learning_history_toolbar.update()
        self.learning_history_toolbar.pack(side="bottom", fill="x")
        self.learning_history_canvas.get_tk_widget().pack(fill="both", expand=True)
        self.learning_history_inspector = MatplotlibValueInspector(
            self.learning_history_canvas,
            self.learning_history_figure,
        )
        self._draw_learning_history(())

    def _build_configure(self, parent: ttk.Frame) -> None:
        self.configure_page = ScrollablePage(parent)
        self.configure_page.pack(fill="both", expand=True)
        parent = self.configure_page.content
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(2, weight=1)
        simple = ttk.LabelFrame(parent, text="Calculation settings", padding=10)
        simple.grid(row=0, column=0, sticky="ew")
        for column in (1, 3, 5):
            simple.columnconfigure(column, weight=1)
        self.config_vars = {
            "equipment_id": tk.StringVar(),
            "service": tk.StringVar(),
            "area": tk.StringVar(),
            "clean_u": tk.StringVar(),
            "dirty_u": tk.StringVar(),
            "correction": tk.StringVar(),
            "spec_mtd_enabled": tk.BooleanVar(),
            "spec_mtd_f": tk.StringVar(),
            "flow_scale": tk.StringVar(),
            "duty": tk.StringVar(),
            "normalization_enabled": tk.BooleanVar(),
            "normalization_exponent": tk.StringVar(),
            "reference_hot_flow": tk.StringVar(),
            "reference_cold_flow": tk.StringVar(),
        }
        ttk.Label(simple, text="Equipment ID").grid(
            row=0,
            column=0,
            sticky="w",
        )
        self.equipment_id_entry = ttk.Entry(
            simple,
            textvariable=self.config_vars["equipment_id"],
            state="readonly",
            width=18,
        )
        self.equipment_id_entry.grid(
            row=0,
            column=1,
            sticky="ew",
            padx=(5, 14),
            pady=3,
        )
        ttk.Label(simple, text="Service / description").grid(
            row=0,
            column=2,
            sticky="w",
        )
        ttk.Entry(
            simple,
            textvariable=self.config_vars["service"],
        ).grid(
            row=0,
            column=3,
            columnspan=3,
            sticky="ew",
            padx=(5, 14),
            pady=3,
        )
        fields = (
            ("Area (ft²)", "area"),
            ("Default Clean U", "clean_u"),
            ("Default Dirty U", "dirty_u"),
            ("LMTD correction factor", "correction"),
            ("Mass-flow multiplier (lb/hr sides)", "flow_scale"),
        )
        for index, (label, key) in enumerate(fields):
            row, pair = divmod(index, 3)
            row += 1
            column = pair * 2
            ttk.Label(simple, text=label).grid(row=row, column=column, sticky="w")
            ttk.Entry(simple, textvariable=self.config_vars[key], width=18).grid(
                row=row,
                column=column + 1,
                sticky="ew",
                padx=(5, 14),
                pady=3,
            )
        ttk.Label(simple, text="Duty source").grid(row=3, column=0, sticky="w")
        ttk.Combobox(
            simple,
            textvariable=self.config_vars["duty"],
            values=tuple(DUTY_LABELS),
            state="readonly",
            width=28,
        ).grid(row=3, column=1, sticky="ew", padx=(5, 14), pady=3)
        self.readiness_preview_var = tk.StringVar(
            value="Readiness is calculated from the setup below."
        )
        ttk.Label(
            simple,
            textvariable=self.readiness_preview_var,
            style="U.Muted.TLabel",
            wraplength=900,
        ).grid(
            row=4,
            column=0,
            columnspan=6,
            sticky="ew",
            pady=(5, 0),
        )

        cp_frame = ttk.Frame(parent)
        cp_frame.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        cp_frame.columnconfigure(0, weight=1)
        cp_frame.columnconfigure(1, weight=1)
        self.side_vars: dict[str, dict[str, tk.Variable]] = {}
        for column, side in enumerate(("hot", "cold")):
            frame = ttk.LabelFrame(
                cp_frame, text=f"{side.title()}-side duty inputs", padding=9
            )
            frame.grid(
                row=0,
                column=column,
                sticky="nsew",
                padx=(0, 6) if column == 0 else (6, 0),
            )
            frame.columnconfigure(1, weight=1)
            variables: dict[str, tk.Variable] = {
                "flow_unit": tk.StringVar(),
                "density": tk.StringVar(),
                "mode": tk.StringVar(),
                "value": tk.StringVar(),
                "percent_source": tk.StringVar(),
                "percent": tk.StringVar(),
                "percent_role": tk.StringVar(),
            }
            self.side_vars[side] = variables
            for row, (label, key, values) in enumerate(
                (
                    ("Flow unit", "flow_unit", tuple(FLOW_UNIT_LABELS)),
                    ("Density (lb/gal; GPM only)", "density", None),
                    ("Method", "mode", tuple(CP_MODE_LABELS)),
                    ("Fixed Cp (Btu/lbm-°F)", "value", None),
                    ("Glycerine % source", "percent_source", tuple(PERCENT_SOURCE_LABELS)),
                    ("Fixed glycerine %", "percent", None),
                    (
                        "Composition tag role",
                        "percent_role",
                        ("hot_glycerine_pct", "cold_glycerine_pct"),
                    ),
                )
            ):
                ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=2)
                if values:
                    ttk.Combobox(
                        frame,
                        textvariable=variables[key],
                        values=values,
                        state="readonly",
                    ).grid(row=row, column=1, sticky="ew", padx=(8, 0), pady=2)
                else:
                    ttk.Entry(frame, textvariable=variables[key]).grid(
                        row=row, column=1, sticky="ew", padx=(8, 0), pady=2
                    )

        lower = ttk.Panedwindow(parent, orient="horizontal")
        lower.grid(row=2, column=0, sticky="nsew", pady=(10, 0))
        mappings = ttk.LabelFrame(lower, text="Historian mappings", padding=8)
        details = ttk.LabelFrame(lower, text="Advanced and provenance", padding=8)
        self.mapping_frame = mappings
        lower.add(mappings, weight=3)
        lower.add(details, weight=2)
        mappings.columnconfigure(0, weight=1)
        mappings.rowconfigure(0, weight=1)
        self.tag_tree = ttk.Treeview(
            mappings,
            columns=("role", "tag", "server", "map"),
            show="headings",
            height=4,
        )
        for column, label, width in (
            ("role", "Role", 140),
            ("tag", "Tag", 145),
            ("server", "Server", 110),
            ("map", "Map", 140),
        ):
            self.tag_tree.heading(column, text=label)
            self.tag_tree.column(column, width=width, anchor="w")
        self.tag_tree.grid(row=0, column=0, sticky="nsew")
        tag_scroll = ttk.Scrollbar(
            mappings,
            orient="horizontal",
            command=self.tag_tree.xview,
        )
        tag_scroll.grid(row=1, column=0, sticky="ew")
        self.tag_scrollbar = tag_scroll
        self.tag_tree.configure(xscrollcommand=tag_scroll.set)
        self.tag_tree.bind("<<TreeviewSelect>>", lambda _event: self._load_tag_editor())
        self.tag_role_var = tk.StringVar()
        self.tag_name_var = tk.StringVar()
        self.tag_server_var = tk.StringVar()
        self.tag_map_var = tk.StringVar()
        editor = ttk.Frame(mappings)
        editor.grid(row=2, column=0, sticky="ew", pady=(7, 0))
        self.mapping_editor = editor
        editor.columnconfigure(1, weight=1)
        self.tag_editor_labels: dict[str, ttk.Label] = {}
        self.tag_editor_entries: dict[str, ttk.Entry] = {}
        for row, (key, label, variable, width) in enumerate(
            (
                ("role", "Mapping role", self.tag_role_var, 20),
                ("tag", "Aspen tag", self.tag_name_var, 20),
                ("server", "Aspen server", self.tag_server_var, 16),
                ("map", "Aspen map", self.tag_map_var, 20),
            )
        ):
            field_label = ttk.Label(editor, text=label)
            field_label.grid(row=row, column=0, sticky="w", pady=2)
            field_entry = ttk.Entry(editor, textvariable=variable, width=width)
            field_entry.grid(
                row=row,
                column=1,
                sticky="ew",
                padx=(10, 0),
                pady=2,
            )
            self.tag_editor_labels[key] = field_label
            self.tag_editor_entries[key] = field_entry
        ttk.Button(
            mappings, text="Update selected mapping", command=self._save_tag_editor
        ).grid(row=3, column=0, sticky="w", pady=(6, 0))

        ttk.Checkbutton(
            details,
            text="Use spec-sheet MTD / corrected LMTD",
            variable=self.config_vars["spec_mtd_enabled"],
        ).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(
            details,
            text="Spec-sheet MTD / corrected LMTD (°F)",
            wraplength=210,
        ).grid(row=1, column=0, sticky="ew", pady=3)
        ttk.Entry(
            details,
            textvariable=self.config_vars["spec_mtd_f"],
        ).grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=3)
        ttk.Label(
            details,
            text=(
                "When enabled, each sample uses correction factor = spec-sheet "
                "MTD ÷ current LMTD, so corrected LMTD equals the spec value."
            ),
            wraplength=410,
            style="U.Muted.TLabel",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(3, 8))
        ttk.Separator(details).grid(
            row=3, column=0, columnspan=2, sticky="ew", pady=(0, 8)
        )
        ttk.Checkbutton(
            details,
            text="Enable workbook-style flow normalization",
            variable=self.config_vars["normalization_enabled"],
        ).grid(row=4, column=0, columnspan=2, sticky="w")
        for row, (label, key) in enumerate(
            (
                ("Flow exponent", "normalization_exponent"),
                ("Reference hot mass flow (lb/hr)", "reference_hot_flow"),
                ("Reference cold mass flow (lb/hr)", "reference_cold_flow"),
            ),
            start=5,
        ):
            ttk.Label(details, text=label).grid(row=row, column=0, sticky="w", pady=3)
            ttk.Entry(details, textvariable=self.config_vars[key]).grid(
                row=row, column=1, sticky="ew", padx=(8, 0), pady=3
            )
        details.columnconfigure(0, weight=2)
        details.columnconfigure(1, weight=1)
        ttk.Label(
            details,
            text=(
                "Normalization is off by default because most workbook sheets do "
                "not expose a trustworthy design-flow pair. When enabled: "
                "U_normalized = U × (reference/current mass flow)^exponent."
            ),
            wraplength=410,
            style="U.Muted.TLabel",
        ).grid(row=8, column=0, columnspan=2, sticky="w", pady=(8, 6))
        ttk.Label(
            details,
            text="Setup notes (editable; saved changes are logged)",
            style="U.Metric.TLabel",
        ).grid(row=9, column=0, columnspan=2, sticky="w", pady=(3, 4))
        self.provenance_text = tk.Text(
            details, height=8, wrap="word", undo=True
        )
        self.provenance_text.grid(row=10, column=0, columnspan=2, sticky="nsew")
        details.rowconfigure(10, weight=1)

        buttons = ttk.Frame(parent)
        buttons.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        buttons.columnconfigure(0, weight=1)
        ttk.Label(
            buttons,
            text=(
                "Overrides and the append-only change log are stored separately "
                "from the shipped workbook seed."
            ),
            style="U.Muted.TLabel",
            wraplength=520,
        ).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 5))
        self.view_equipment_audit_button = ttk.Button(
            buttons,
            text="View change log…",
            command=self._view_equipment_change_log,
        )
        self.view_equipment_audit_button.grid(row=1, column=0, sticky="w")
        self.restore_defaults_button = ttk.Button(
            buttons,
            text="Restore catalog defaults",
            command=self._restore_defaults,
        )
        self.restore_defaults_button.grid(
            row=1,
            column=2,
            sticky="e",
            padx=(7, 0),
        )
        self.save_equipment_button = ttk.Button(
            buttons,
            text="Save equipment override",
            command=self._save_configuration,
        )
        self.save_equipment_button.grid(
            row=1,
            column=3,
            sticky="e",
            padx=(7, 0),
        )
        readiness_variables = [
            self.config_vars["area"],
            self.config_vars["clean_u"],
            self.config_vars["spec_mtd_enabled"],
            self.config_vars["spec_mtd_f"],
            *(
                variable
                for side in self.side_vars.values()
                for variable in side.values()
            ),
        ]
        for variable in readiness_variables:
            variable.trace_add(
                "write",
                lambda *_args: self._schedule_readiness_preview(),
            )

    def _refresh_equipment(self, selected_id: str | None = None) -> None:
        if not hasattr(self, "equipment_tree"):
            return
        query = self.equipment_search_var.get().strip().casefold()
        self.equipment_tree.delete(*self.equipment_tree.get_children())
        for item in self.catalog.equipment:
            text = f"{item['id']} {item.get('service', '')}".casefold()
            if query and query not in text:
                continue
            status, _issues = equipment_readiness(item)
            iid = str(item["id"])
            self.equipment_tree.insert("", "end", iid=iid, values=(iid, status))
        if selected_id and self.equipment_tree.exists(selected_id):
            self.equipment_tree.selection_set(selected_id)
            self.equipment_tree.focus(selected_id)
        self.remove_equipment_button.configure(
            state="normal" if self.equipment_tree.selection() else "disabled"
        )
        self.restore_equipment_button.configure(
            state="normal" if self.catalog.hidden_equipment else "disabled"
        )

    def _equipment_selected(self) -> None:
        selected = self.equipment_tree.selection()
        if not selected:
            self.remove_equipment_button.configure(state="disabled")
            return
        self.remove_equipment_button.configure(state="normal")
        previous_equipment_id = (
            str(self.current["id"])
            if self.current is not None
            else None
        )
        self.current = self.catalog.get(selected[0])
        equipment_changed = previous_equipment_id != str(self.current["id"])
        if equipment_changed:
            self.active_config_path = None
            self.saved_config_var.set(NO_SAVED_CONFIG_LABEL)
        self._load_current()
        self._refresh_analysis_configs()
        if equipment_changed:
            self.status_var.set(
                f"Selected {self.current['id']}. Saved configurations are limited "
                "to this exchanger."
            )

    def _load_current(self) -> None:
        if self.current is None:
            return
        item = self.current
        status, issues = equipment_readiness(item)
        self.selection_title.configure(
            text=f"{item['id']} — {item.get('service', '')}"
        )
        self.trend_equipment_var.set(
            f"{item['id']} — {item.get('service', '')}"
        )
        tags = item.get("tags", {})
        mapped = sum(
            1
            for binding in tags.values()
            if isinstance(binding, Mapping) and binding.get("tag")
        )
        detail = (
            f"{status} • {mapped} mapped values • area {_fmt(item.get('area_ft2'), 1)} ft²"
        )
        if issues:
            detail += " • Missing: " + ", ".join(issues)
        if item.get("_has_override"):
            detail += " • Local override active"
        if self.learning_store.applied_setpoints(str(item["id"]), self.conditions):
            detail += " • Condition-profile U references active"
        self.selection_detail.configure(text=detail)
        self.config_vars["equipment_id"].set(str(item["id"]))
        self.config_vars["service"].set(str(item.get("service", "")))
        for key, source_key in (
            ("area", "area_ft2"),
            ("clean_u", "clean_u"),
            ("dirty_u", "dirty_u"),
            ("correction", "correction_factor"),
        ):
            value = item.get(source_key)
            self.config_vars[key].set("" if value is None else f"{float(value):g}")
        defaults = item.get("_defaults", {})
        flow_scale = item.get(
            "flow_scale_to_lb_per_hr",
            defaults.get("flow_scale_to_lb_per_hr", 1),
        )
        self.config_vars["flow_scale"].set(f"{float(flow_scale):g}")
        spec_mtd = item.get(
            "spec_mtd_correction",
            defaults.get("spec_mtd_correction", {}),
        )
        if not isinstance(spec_mtd, Mapping):
            spec_mtd = {}
        self.config_vars["spec_mtd_enabled"].set(
            bool(spec_mtd.get("enabled"))
        )
        spec_mtd_f = spec_mtd.get("spec_mtd_f")
        self.config_vars["spec_mtd_f"].set(
            "" if spec_mtd_f is None else f"{float(spec_mtd_f):g}"
        )
        duty = str(item.get("duty_method", defaults.get("duty_method", "auto")))
        self.config_vars["duty"].set(DUTY_NAMES.get(duty, DUTY_NAMES["auto"]))
        normalization = item.get(
            "normalization", defaults.get("normalization", {})
        )
        if not isinstance(normalization, Mapping):
            normalization = {}
        self.config_vars["normalization_enabled"].set(
            bool(normalization.get("enabled"))
        )
        for key in (
            "exponent",
            "reference_hot_flow",
            "reference_cold_flow",
        ):
            value = normalization.get(key)
            target = (
                "normalization_exponent" if key == "exponent" else key
            )
            self.config_vars[target].set(
                "" if value is None else f"{float(value):g}"
            )
        for side in ("hot", "cold"):
            cp = item.get(side, {}).get("cp", {})
            mode = str(cp.get("mode", "fixed"))
            variables = self.side_vars[side]
            flow = side_flow_configuration(item, side)
            variables["flow_unit"].set(
                FLOW_UNIT_NAMES.get(str(flow.get("unit")), "lb/hr")
            )
            density = flow.get("density_lb_per_gal")
            variables["density"].set(
                "" if density is None else f"{float(density):g}"
            )
            variables["mode"].set(CP_MODE_NAMES.get(mode, "Fixed Cp"))
            value = cp.get("value")
            variables["value"].set("" if value is None else f"{float(value):g}")
            source = str(cp.get("glycerine_percent_source", "fixed"))
            variables["percent_source"].set(
                PERCENT_SOURCE_NAMES.get(source, "Fixed %")
            )
            percent = cp.get("glycerine_percent")
            variables["percent"].set(
                "" if percent is None else f"{float(percent):g}"
            )
            variables["percent_role"].set(
                str(
                    cp.get("glycerine_percent_tag_role")
                    or f"{side}_glycerine_pct"
                )
            )
        self._refresh_tag_tree()
        source = item.get("source", {})
        if not isinstance(source, Mapping):
            source = {}
        notes = item.get("audit_notes", [])
        saved_setup_notes = item.get("setup_notes")
        provenance = (
            str(saved_setup_notes)
            if isinstance(saved_setup_notes, str)
            else (
                f"Workbook sheet: {source.get('sheet', 'user-created')}\n"
                f"Tag source: {source.get('tag_range', 'not specified')}\n"
                f"Area source: {source.get('area_cell', 'not specified')}\n"
                f"Clean-U source: {source.get('clean_u_cell', 'not specified')}\n"
                f"Spec-MTD source: {source.get('spec_mtd_cell', 'not specified')}\n\n"
                + (
                    "\n".join(f"• {note}" for note in notes)
                    or "No workbook audit warnings."
                )
            )
        )
        self.provenance_text.delete("1.0", "end")
        self.provenance_text.insert("1.0", provenance)
        self._loaded_setup_notes = provenance
        self.last_samples = ()
        self.last_summary = None
        self.last_clean_date = None
        self.last_analysis_equipment_id = None
        self.last_analysis_profile_id = None
        self.last_analysis_start = None
        self.last_analysis_end = None
        self.last_analysis_item = None
        self.last_rejected_glycerine_percent = 0
        self.export_button.configure(state="disabled")
        self._clear_plot()
        self._clear_duty_reconciliation()
        for variable in self.metric_vars.values():
            variable.set("—")
        self._selected_learning_event_id = None
        self._refresh_learning_profile()
        self._schedule_readiness_preview()

    def _refresh_tag_tree(self) -> None:
        self.tag_tree.delete(*self.tag_tree.get_children())
        if self.current is None:
            return
        tags = self.current.setdefault("tags", {})
        roles = list(TAG_ROLES)
        roles.extend(role for role in tags if role not in roles)
        for role in roles:
            binding = tags.get(role, {})
            self.tag_tree.insert(
                "",
                "end",
                iid=role,
                values=(
                    role,
                    binding.get("tag", ""),
                    binding.get("server", ""),
                    binding.get("map", ""),
                ),
            )

    def _load_tag_editor(self) -> None:
        selected = self.tag_tree.selection()
        if not selected or self.current is None:
            return
        role = selected[0]
        binding = self.current.get("tags", {}).get(role, {})
        self.tag_role_var.set(role)
        self.tag_name_var.set(str(binding.get("tag", "")))
        self.tag_server_var.set(str(binding.get("server", "")))
        self.tag_map_var.set(str(binding.get("map", "")))

    def _confirm_equipment_changes(
        self,
        title: str,
        prompt: str,
        changes: Sequence[Mapping[str, Any]] = (),
        *,
        note: str = "",
    ) -> bool:
        dialog = EquipmentChangeConfirmationDialog(
            self,
            title=title,
            prompt=prompt,
            changes=changes,
            note=note,
        )
        self.wait_window(dialog)
        return dialog.result

    def _append_equipment_audit(
        self,
        equipment_id: str,
        action: str,
        changes: Sequence[Mapping[str, Any]] = (),
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        try:
            self.equipment_audit_log.append(
                equipment_id,
                action,
                changes,
                details=details,
            )
        except (OSError, ValueError) as exc:
            messagebox.showwarning(
                "Equipment change log",
                (
                    "The equipment change succeeded, but LENZ could not "
                    f"write its audit entry:\n\n{exc}"
                ),
                parent=self,
            )

    def _view_equipment_change_log(self) -> None:
        try:
            records = self.equipment_audit_log.records()
        except ValueError as exc:
            messagebox.showwarning(
                "Equipment change log",
                str(exc),
                parent=self,
            )
            return
        dialog = tk.Toplevel(self)
        dialog.title("Equipment setup change log")
        dialog.transient(self)
        dialog.minsize(640, 420)
        set_preferred_window_size(dialog, 920, 620)
        body = ttk.Frame(dialog, padding=12)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)
        ttk.Label(
            body,
            text=f"Append-only local log: {self.equipment_audit_log.path}",
            style="U.Muted.TLabel",
            wraplength=850,
        ).grid(row=0, column=0, sticky="ew", pady=(0, 7))
        log_frame = ttk.Frame(body)
        log_frame.grid(row=1, column=0, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        text = tk.Text(
            log_frame,
            wrap="word",
            state="normal",
            font=("Consolas", 9),
        )
        text.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(
            log_frame,
            orient="vertical",
            command=text.yview,
        )
        scroll.grid(row=0, column=1, sticky="ns")
        text.configure(yscrollcommand=scroll.set)
        if not records:
            text.insert("1.0", "No equipment setup changes have been logged yet.")
        else:
            for record in reversed(records):
                timestamp = str(record.get("timestamp") or "Unknown time")
                equipment_id = str(record.get("equipment_id") or "Unknown exchanger")
                action = str(record.get("action") or "Unknown action")
                user = str(record.get("user") or "Unknown user")
                workstation = str(record.get("workstation") or "").strip()
                actor = f"{user} @ {workstation}" if workstation else user
                text.insert(
                    "end",
                    f"{timestamp}\n{equipment_id} — {action}\nBy: {actor}\n",
                )
                changes = record.get("changes", ())
                if isinstance(changes, list) and changes:
                    text.insert("end", _equipment_change_summary(changes) + "\n")
                details = record.get("details")
                if isinstance(details, Mapping) and details:
                    text.insert(
                        "end",
                        "Details: "
                        + json.dumps(
                            details,
                            ensure_ascii=False,
                            sort_keys=True,
                        )
                        + "\n",
                    )
                text.insert("end", "\n" + ("—" * 72) + "\n\n")
        text.configure(state="disabled")
        ttk.Button(
            body,
            text="Close",
            command=dialog.destroy,
        ).grid(row=2, column=0, sticky="e", pady=(8, 0))

    def _save_tag_editor(self) -> None:
        if self.current is None:
            return
        role = self.tag_role_var.get().strip()
        if not role:
            messagebox.showwarning(
                "Historian mapping", "Select a mapping row first.", parent=self
            )
            return
        old_binding = copy.deepcopy(
            self.current.setdefault("tags", {}).get(role, {})
        )
        new_binding = {
            **old_binding,
            "tag": self.tag_name_var.get().strip(),
            "server": self.tag_server_var.get().strip(),
            "map": self.tag_map_var.get().strip(),
        }
        changes = configuration_changes(
            {"tags": {role: old_binding}},
            {"tags": {role: new_binding}},
        )
        if not changes:
            messagebox.showinfo(
                "Historian mapping",
                "No mapping values changed.",
                parent=self,
            )
            return
        if not self._confirm_equipment_changes(
            "Confirm mapping change",
            f"Update the {role} mapping for {self.current['id']}?",
            changes,
            note=(
                "This updates the current editing draft. Use Save equipment "
                "override to persist it."
            ),
        ):
            return
        self.current.setdefault("tags", {})[role] = new_binding
        self._refresh_tag_tree()
        self.tag_tree.selection_set(role)
        self._schedule_readiness_preview()
        self._append_equipment_audit(
            str(self.current["id"]),
            "Mapping draft updated",
            changes,
            details={"mapping_role": role, "persisted": False},
        )

    def _schedule_readiness_preview(self) -> None:
        if self._readiness_after_id is None:
            self._readiness_after_id = self.after_idle(
                self._run_scheduled_readiness_preview
            )

    def _run_scheduled_readiness_preview(self) -> None:
        self._readiness_after_id = None
        self._refresh_readiness_preview()

    def _refresh_readiness_preview(self) -> None:
        if self.current is None:
            self.readiness_preview_var.set(
                "Select an exchanger to see its calculated readiness."
            )
            return
        item = copy.deepcopy(self.current)
        item["area_ft2"] = self.config_vars["area"].get().strip()
        item["clean_u"] = self.config_vars["clean_u"].get().strip()
        item["spec_mtd_correction"] = {
            "enabled": bool(self.config_vars["spec_mtd_enabled"].get()),
            "spec_mtd_f": self.config_vars["spec_mtd_f"].get().strip(),
        }
        for side in ("hot", "cold"):
            variables = self.side_vars[side]
            item.setdefault(side, {})["flow"] = {
                "unit": FLOW_UNIT_LABELS.get(
                    str(variables["flow_unit"].get()),
                    "lb_per_hr",
                ),
                "density_lb_per_gal": str(
                    variables["density"].get()
                ).strip(),
            }
            mode = CP_MODE_LABELS.get(
                str(variables["mode"].get()),
                "fixed",
            )
            cp: dict[str, Any] = {
                "mode": mode,
                "value": str(variables["value"].get()).strip(),
            }
            if mode == "glycerine_water":
                cp.update(
                    {
                        "glycerine_percent_source": PERCENT_SOURCE_LABELS.get(
                            str(variables["percent_source"].get()),
                            "fixed",
                        ),
                        "glycerine_percent": str(
                            variables["percent"].get()
                        ).strip(),
                        "glycerine_percent_tag_role": str(
                            variables["percent_role"].get()
                        ).strip(),
                    }
                )
            item.setdefault(side, {})["cp"] = cp
        status, issues = equipment_readiness(item)
        detail = f"Calculated readiness: {status}"
        if issues:
            detail += " — Missing: " + ", ".join(issues)
        elif status == "Ready (no clean U)":
            detail += " — U can be calculated; % of clean U has no default reference."
        elif status.startswith("Ready ("):
            detail += " — Duty will use the complete flow + Cp side."
        else:
            detail += " — Required mappings, area, Cp, and Clean U are present."
        self.readiness_preview_var.set(detail)

    def _collect_configuration(self) -> dict[str, Any]:
        if self.current is None:
            raise ValueError("Select an exchanger.")
        item = copy.deepcopy(self.current)
        item["service"] = self.config_vars["service"].get().strip()
        setup_notes = self.provenance_text.get("1.0", "end-1c")
        if "setup_notes" in item or setup_notes != self._loaded_setup_notes:
            item["setup_notes"] = setup_notes
        item["area_ft2"] = _number(self.config_vars["area"].get(), "Area")
        if item["area_ft2"] <= 0:
            raise ValueError("Area must be greater than zero.")
        item["clean_u"] = _number(
            self.config_vars["clean_u"].get(), "Clean U", optional=True
        )
        item["dirty_u"] = _number(
            self.config_vars["dirty_u"].get(), "Dirty U", optional=True
        )
        item["correction_factor"] = _number(
            self.config_vars["correction"].get(), "Correction factor"
        )
        if item["correction_factor"] <= 0:
            raise ValueError("Correction factor must be greater than zero.")
        item["spec_mtd_correction"] = {
            "enabled": bool(self.config_vars["spec_mtd_enabled"].get()),
            "spec_mtd_f": _number(
                self.config_vars["spec_mtd_f"].get(),
                "Spec-sheet MTD / corrected LMTD",
                optional=True,
            ),
        }
        if (
            item["spec_mtd_correction"]["enabled"]
            and item["spec_mtd_correction"]["spec_mtd_f"] is None
        ):
            raise ValueError(
                "Enter a spec-sheet MTD / corrected LMTD greater than zero, "
                "or turn off spec-sheet correction."
            )
        if (
            item["spec_mtd_correction"]["spec_mtd_f"] is not None
            and item["spec_mtd_correction"]["spec_mtd_f"] <= 0
        ):
            raise ValueError(
                "Spec-sheet MTD / corrected LMTD must be greater than zero."
            )
        item["flow_scale_to_lb_per_hr"] = _number(
            self.config_vars["flow_scale"].get(), "Flow multiplier"
        )
        if item["flow_scale_to_lb_per_hr"] <= 0:
            raise ValueError("Flow multiplier must be greater than zero.")
        item["duty_method"] = DUTY_LABELS.get(
            self.config_vars["duty"].get(), "auto"
        )
        for side in ("hot", "cold"):
            variables = self.side_vars[side]
            density = _number(
                str(variables["density"].get()),
                f"{side.title()}-side density",
                optional=True,
            )
            if density is not None and density <= 0:
                raise ValueError(
                    f"{side.title()}-side density must be greater than zero."
                )
            item.setdefault(side, {})["flow"] = {
                "unit": FLOW_UNIT_LABELS.get(
                    str(variables["flow_unit"].get()),
                    "lb_per_hr",
                ),
                "density_lb_per_gal": density,
            }
            mode = CP_MODE_LABELS.get(str(variables["mode"].get()), "fixed")
            cp: dict[str, Any] = {"mode": mode}
            if mode == "fixed":
                cp["value"] = _number(
                    str(variables["value"].get()),
                    f"{side.title()} Cp",
                    optional=True,
                )
            else:
                cp.update(
                    {
                        "profile": "glycerine_water_demo",
                        "glycerine_percent_source": PERCENT_SOURCE_LABELS.get(
                            str(variables["percent_source"].get()), "fixed"
                        ),
                        "glycerine_percent": _number(
                            str(variables["percent"].get()),
                            f"{side.title()} glycerine %",
                            optional=True,
                        ),
                        "glycerine_percent_tag_role": str(
                            variables["percent_role"].get()
                        ).strip(),
                    }
                )
            item.setdefault(side, {})["cp"] = cp
        item["normalization"] = {
            "enabled": bool(self.config_vars["normalization_enabled"].get()),
            "exponent": _number(
                self.config_vars["normalization_exponent"].get(),
                "Normalization exponent",
            ),
            "reference_hot_flow": _number(
                self.config_vars["reference_hot_flow"].get(),
                "Reference hot flow",
                optional=True,
            ),
            "reference_cold_flow": _number(
                self.config_vars["reference_cold_flow"].get(),
                "Reference cold flow",
                optional=True,
            ),
        }
        return canonicalize_equipment_config(item)

    def _save_configuration(self) -> None:
        try:
            item = self._collect_configuration()
            before = self.catalog.get(str(item["id"]))
        except ValueError as exc:
            messagebox.showwarning("Equipment setup", str(exc), parent=self)
            return
        changes = configuration_changes(before, item)
        if not changes:
            messagebox.showinfo(
                "Equipment setup",
                "No equipment setup values changed.",
                parent=self,
            )
            return
        if not self._confirm_equipment_changes(
            "Confirm equipment changes",
            f"Save these equipment setup changes for {item['id']}?",
            changes,
        ):
            return
        try:
            destination = self.catalog.save_override(item)
        except ValueError as exc:
            messagebox.showwarning("Equipment setup", str(exc), parent=self)
            return
        self._append_equipment_audit(
            str(item["id"]),
            "Equipment override saved",
            changes,
            details={"override_path": str(destination)},
        )
        self._refresh_equipment(item["id"])
        self.current = self.catalog.get(item["id"])
        self._load_current()
        messagebox.showinfo(
            "Equipment setup",
            f"Saved editable override:\n{destination}",
            parent=self,
        )

    def _restore_defaults(self) -> None:
        if self.current is None:
            return
        equipment_id = str(self.current["id"])
        before = self.catalog.get(equipment_id)
        if not before.get("_has_override"):
            messagebox.showinfo(
                "Equipment setup",
                "This exchanger is already using the workbook seed.",
                parent=self,
            )
            return
        workbook_default = self.catalog.workbook_default(equipment_id)
        if workbook_default is None:
            messagebox.showinfo(
                "Equipment setup",
                (
                    "This is a user-created exchanger, so it has no workbook "
                    "defaults to restore."
                ),
                parent=self,
            )
            return
        changes = configuration_changes(before, workbook_default)
        if not self._confirm_equipment_changes(
            "Confirm workbook restore",
            f"Restore the shipped workbook values for {equipment_id}?",
            changes,
            note="The current local override will be removed.",
        ):
            return
        if not self.catalog.remove_override(equipment_id):
            messagebox.showinfo(
                "Equipment setup",
                "This exchanger is already using the workbook seed.",
                parent=self,
            )
            return
        self._append_equipment_audit(
            equipment_id,
            "Catalog defaults restored",
            changes,
        )
        self._refresh_equipment(equipment_id)
        self.current = self.catalog.get(equipment_id)
        self._load_current()

    def _save_equipment_import_template(self) -> None:
        destination = filedialog.asksaveasfilename(
            parent=self,
            title="Save LENZ U-value import template",
            defaultextension=".xlsx",
            initialfile=U_VALUE_IMPORT_TEMPLATE_NAME,
            filetypes=(("Excel workbook", "*.xlsx"),),
        )
        if not destination:
            return
        try:
            save_equipment_template(Path(destination))
        except OSError as exc:
            messagebox.showerror(
                "Save workbook template",
                f"Could not save the template:\n\n{exc}",
                parent=self,
            )
            return
        self.status_var.set(f"Saved U-value workbook template to {destination}")

    def _import_equipment_workbook(self) -> None:
        selected_path = filedialog.askopenfilename(
            parent=self,
            title="Import heat exchanger workbook",
            filetypes=(
                ("Excel workbooks", "*.xlsx *.xlsm"),
                ("Excel workbook", "*.xlsx"),
                ("Macro-enabled workbook", "*.xlsm"),
                ("All files", "*.*"),
            ),
        )
        if not selected_path:
            return
        try:
            workbook_result = read_equipment_workbook(selected_path)
        except EquipmentWorkbookError as exc:
            messagebox.showerror(
                "Import exchanger workbook",
                str(exc),
                parent=self,
            )
            return

        dialog = EquipmentWorkbookImportDialog(
            self,
            workbook_result,
            active_ids=tuple(str(item["id"]) for item in self.catalog.equipment),
            hidden_ids=tuple(
                str(item["id"]) for item in self.catalog.hidden_equipment
            ),
        )
        self.wait_window(dialog)
        if dialog.result is None:
            return
        selected_sheets = dialog.result
        reviewed_sheets = tuple(
            getattr(dialog, "reviewed_sheets", workbook_result.sheets)
        )
        before_by_id = {
            str(item["id"]).upper(): copy.deepcopy(item)
            for item in (*self.catalog.equipment, *self.catalog.hidden_equipment)
        }
        active_ids = {
            str(item["id"]).upper() for item in self.catalog.equipment
        }
        hidden_ids = {
            str(item["id"]).upper() for item in self.catalog.hidden_equipment
        }
        equipment_items = tuple(
            sheet.equipment
            for sheet in selected_sheets
            if sheet.equipment is not None
        )
        try:
            destination = self.catalog.save_overrides(equipment_items)
        except (OSError, ValueError) as exc:
            messagebox.showerror(
                "Import exchanger workbook",
                (
                    "No exchanger changes were saved. LENZ writes the valid "
                    f"batch atomically, and the write failed:\n\n{exc}"
                ),
                parent=self,
            )
            return

        for sheet in selected_sheets:
            equipment_id = sheet.equipment_id.upper()
            after = self.catalog.get(equipment_id)
            self._append_equipment_audit(
                equipment_id,
                "Equipment workbook imported",
                configuration_changes(before_by_id.get(equipment_id, {}), after),
                details={
                    "workbook": str(workbook_result.path),
                    "worksheet": sheet.sheet_name,
                    "detected_layout": sheet.source_format,
                    "warnings": [issue.display for issue in sheet.warnings],
                    "override_path": str(destination),
                },
            )

        created_count = sum(
            sheet.equipment_id.upper() not in active_ids | hidden_ids
            for sheet in selected_sheets
        )
        restored_count = sum(
            sheet.equipment_id.upper() in hidden_ids for sheet in selected_sheets
        )
        updated_count = len(selected_sheets) - created_count - restored_count
        warning_count = sum(len(sheet.warnings) for sheet in selected_sheets)
        self.condition_tags = self._configured_condition_tags()
        last_id = selected_sheets[-1].equipment_id
        self.equipment_search_var.set("")
        self._refresh_equipment(last_id)
        self.current = self.catalog.get(last_id)
        self._load_current()
        self.notebook.select(self.configure_tab)
        summary = (
            f"Imported {len(selected_sheets)} exchanger(s): {created_count} created, "
            f"{updated_count} updated, {restored_count} restored."
        )
        rejected_count = sum(
            sheet.equipment is not None and not sheet.importable
            for sheet in reviewed_sheets
        )
        if rejected_count:
            summary += f" {rejected_count} worksheet(s) with errors were not imported."
        unselected_count = sum(sheet.importable for sheet in reviewed_sheets) - len(
            selected_sheets
        )
        if unselected_count:
            summary += f" {unselected_count} valid worksheet(s) were not selected."
        if warning_count:
            summary += f" Review {warning_count} warning(s) in the imported setups."
        self.status_var.set(summary)
        messagebox.showinfo(
            "Import exchanger workbook",
            summary,
            parent=self,
        )

    def _new_equipment(self) -> None:
        dialog = NewEquipmentDialog(self)
        self.wait_window(dialog)
        if dialog.result is None:
            return
        equipment_id, service = dialog.result
        if any(item["id"] == equipment_id for item in self.catalog.equipment):
            messagebox.showwarning(
                "New exchanger", "That equipment ID already exists.", parent=self
            )
            return
        hidden_match = next(
            (
                item
                for item in self.catalog.hidden_equipment
                if str(item["id"]).upper() == equipment_id
            ),
            None,
        )
        if hidden_match is not None:
            if self._confirm_equipment_changes(
                "Restore exchanger",
                f"{equipment_id} was previously removed. Restore its saved setup?",
            ):
                self.catalog.restore_equipment(str(hidden_match["id"]))
                self._append_equipment_audit(
                    equipment_id,
                    "Removed exchanger restored",
                    details={"source": "new-exchanger duplicate check"},
                )
                self.equipment_search_var.set("")
                self._refresh_equipment(equipment_id)
                self.current = self.catalog.get(equipment_id)
                self._load_current()
                self.notebook.select(self.configure_tab)
            return
        item: dict[str, Any] = {
            "id": equipment_id,
            "service": service,
            "area_ft2": 1.0,
            "clean_u": None,
            "dirty_u": None,
            "correction_factor": 1.0,
            "spec_mtd_correction": {
                "enabled": False,
                "spec_mtd_f": None,
            },
            "flow_scale_to_lb_per_hr": 1.0,
            "duty_method": "auto",
            "tags": {
                role: {"tag": "", "server": "ExampleHistorian", "map": "IP_ANALOGMAP"}
                for role in TAG_ROLES
            },
            "hot": {
                "flow": {"unit": "lb_per_hr", "density_lb_per_gal": None},
                "cp": {"mode": "fixed", "value": None},
            },
            "cold": {
                "flow": {"unit": "lb_per_hr", "density_lb_per_gal": None},
                "cp": {"mode": "fixed", "value": None},
            },
            "normalization": {
                "enabled": False,
                "exponent": 0.8,
                "reference_hot_flow": None,
                "reference_cold_flow": None,
            },
            "source": {"sheet": "user-created"},
        }
        changes = configuration_changes({}, item)
        if not self._confirm_equipment_changes(
            "Confirm new exchanger",
            f"Create the new exchanger {equipment_id}?",
            changes,
        ):
            return
        self.catalog.save_override(item)
        self._append_equipment_audit(
            equipment_id,
            "Exchanger created",
            changes,
        )
        self._refresh_equipment(equipment_id)
        self.current = self.catalog.get(equipment_id)
        self._load_current()
        self.notebook.select(self.configure_tab)

    def _remove_equipment(self) -> None:
        selected = self.equipment_tree.selection()
        if not selected:
            return
        equipment_id = selected[0]
        item = self.catalog.get(equipment_id)
        service = str(item.get("service", "")).strip()
        label = f"{equipment_id} — {service}" if service else equipment_id
        if not self._confirm_equipment_changes(
            "Remove exchanger",
            (
                f"Remove {label} from LENZ?"
            ),
            note=(
                "Its setup, saved configurations, and U-reference history "
                "will be kept. You can bring it back with Restore removed."
            ),
        ):
            return
        visible = list(self.equipment_tree.get_children())
        selected_index = visible.index(equipment_id)
        if not self.catalog.hide_equipment(equipment_id):
            messagebox.showwarning(
                "Remove exchanger",
                "The exchanger could not be found.",
                parent=self,
            )
            return
        self._append_equipment_audit(
            equipment_id,
            "Exchanger removed from active list",
            details={"service": service, "recoverable": True},
        )
        self.current = None
        self._refresh_equipment()
        remaining = list(self.equipment_tree.get_children())
        if remaining:
            replacement = remaining[min(selected_index, len(remaining) - 1)]
            self.equipment_tree.selection_set(replacement)
            self.equipment_tree.focus(replacement)
            self._equipment_selected()
        self.status_var.set(
            f"Removed {equipment_id}. Its data was kept and can be restored."
        )

    def _restore_equipment(self) -> None:
        hidden = tuple(self.catalog.hidden_equipment)
        if not hidden:
            messagebox.showinfo(
                "Restore exchanger",
                "There are no removed exchangers.",
                parent=self,
            )
            return
        choices = "\n".join(
            (
                f"{item['id']} — {item.get('service', '')}"
                if item.get("service")
                else str(item["id"])
            )
            for item in hidden
        )
        requested = simpledialog.askstring(
            "Restore exchanger",
            f"Removed exchangers:\n\n{choices}\n\nEquipment ID to restore:",
            initialvalue=str(hidden[0]["id"]),
            parent=self,
        )
        if not requested:
            return
        match = next(
            (
                item
                for item in hidden
                if str(item["id"]).casefold() == requested.strip().casefold()
            ),
            None,
        )
        if match is None:
            messagebox.showwarning(
                "Restore exchanger",
                "Enter one of the listed equipment IDs.",
                parent=self,
            )
            return
        equipment_id = str(match["id"])
        if not self._confirm_equipment_changes(
            "Confirm exchanger restore",
            f"Restore {equipment_id} to the active exchanger list?",
            note="Its saved setup and history will become available again.",
        ):
            return
        self.catalog.restore_equipment(equipment_id)
        self._append_equipment_audit(
            equipment_id,
            "Exchanger restored to active list",
            details={"recoverable_removal_reversed": True},
        )
        self.equipment_search_var.set("")
        self._refresh_equipment(equipment_id)
        self.current = self.catalog.get(equipment_id)
        self._load_current()
        self.status_var.set(f"Restored {equipment_id}.")

    def _current_learning_profile(self) -> dict[str, Any] | None:
        if self.current is None:
            return None
        return self.learning_store.get_or_create_profile(
            str(self.current["id"]),
            self.conditions,
        )

    def _rename_learning_profile(self) -> None:
        if self.current is None:
            return
        profile = self._current_learning_profile()
        if profile is None:
            return
        name = simpledialog.askstring(
            "Rename condition profile",
            "Profile name:",
            initialvalue=str(profile.get("name") or ""),
            parent=self,
        )
        if name is None:
            return
        try:
            self.learning_store.rename_profile(
                str(self.current["id"]),
                str(profile["profile_id"]),
                name,
            )
        except ValueError as exc:
            messagebox.showwarning("Condition profile", str(exc), parent=self)
            return
        self._refresh_learning_profile()

    def _refresh_learning_profile(self) -> None:
        if not hasattr(self, "learning_event_tree") or self.current is None:
            return
        profile = self._current_learning_profile()
        if profile is None:
            return
        self.learning_profile_var.set(
            f"{self.current['id']} — {profile.get('name', 'Condition profile')}"
        )
        self.learning_conditions_var.set(
            "No conditions; all valid operating points are eligible."
            if not self.conditions
            else " AND ".join(condition.display for condition in self.conditions)
        )
        self._refresh_learning_events()
        self._refresh_learning_recommendation()

    def _refresh_learning_events(self) -> None:
        if self.current is None:
            return
        profile = self._current_learning_profile()
        if profile is None:
            return
        evidence_rows = profile.get("event_evidence", {})
        selected = self._selected_learning_event_id
        self.learning_event_tree.delete(*self.learning_event_tree.get_children())
        for event in self.learning_store.events(str(self.current["id"])):
            event_id = str(event["event_id"])
            occurred_label = str(event.get("occurred_at", ""))
            if event_date_precision(event) == DATE_PRECISION_DATE_ONLY:
                occurred_label = f"{occurred_label[:10]} (time unknown)"
            evidence = (
                evidence_rows.get(event_id, {})
                if isinstance(evidence_rows, Mapping)
                else {}
            )
            clean_count = (
                evidence.get("clean_stats", {}).get("count", 0)
                if isinstance(evidence, Mapping)
                else 0
            )
            dirty_count = (
                evidence.get("dirty_stats", {}).get("count", 0)
                if isinstance(evidence, Mapping)
                else 0
            )
            status = (
                f"{dirty_count:,} dirty / {clean_count:,} clean"
                if clean_count and dirty_count
                else "Not calculated"
            )
            included = bool(evidence.get("included", True))
            self.learning_event_tree.insert(
                "",
                "end",
                iid=event_id,
                values=(
                    occurred_label,
                    event.get("cleaning_type", ""),
                    "Yes" if included else "No",
                    status,
                ),
            )
        if selected and self.learning_event_tree.exists(selected):
            self.learning_event_tree.selection_set(selected)
            self.learning_event_tree.focus(selected)
        elif self.learning_event_tree.get_children():
            first = self.learning_event_tree.get_children()[0]
            self.learning_event_tree.selection_set(first)
            self.learning_event_tree.focus(first)
            self._selected_learning_event_id = first
        else:
            self._selected_learning_event_id = None
        self._learning_event_selected()
        state = "normal" if self.learning_event_tree.get_children() else "disabled"
        self.recalculate_all_learning_button.configure(state=state)

    def _selected_learning_event(self) -> dict[str, Any] | None:
        if self.current is None:
            return None
        selected = self.learning_event_tree.selection()
        if not selected:
            return None
        event_id = str(selected[0])
        return next(
            (
                event
                for event in self.learning_store.events(str(self.current["id"]))
                if event.get("event_id") == event_id
            ),
            None,
        )

    @staticmethod
    def _learning_ranges_from_analysis(
        start: datetime,
        end: datetime,
        cleaning_date: datetime,
        *,
        date_precision: str = DATE_PRECISION_EXACT_TIME,
    ) -> dict[str, str]:
        if date_precision == DATE_PRECISION_DATE_ONLY:
            cleaning_start = datetime.combine(
                cleaning_date.date(),
                datetime.min.time(),
            )
            clean_start = cleaning_start + timedelta(days=1)
            dirty_end = cleaning_start - timedelta(seconds=1)
            if not start < dirty_end or not clean_start < end:
                raise ValueError(
                    "The full date-only cleaning day must be inside the analysis "
                    "window with evidence available on both sides."
                )
        else:
            cleaning_start = cleaning_date
            clean_start = cleaning_date
            dirty_end = cleaning_date
        if not start < cleaning_start < end:
            raise ValueError(
                "Cleaning date and time must be inside the analysis window."
            )
        return {
            "dirty_start": start.isoformat(sep=" ", timespec="seconds"),
            "dirty_end": dirty_end.isoformat(sep=" ", timespec="seconds"),
            "clean_start": clean_start.isoformat(sep=" ", timespec="seconds"),
            "clean_end": end.isoformat(sep=" ", timespec="seconds"),
        }

    def _clear_learning_editor(self) -> None:
        for variable in self.learning_range_vars.values():
            variable.set("")
        self._show_learning_stats(None)

    def _analysis_ranges_for_event(
        self,
        event: Mapping[str, Any],
    ) -> dict[str, str] | None:
        if (
            self.current is None
            or self.last_analysis_equipment_id != str(self.current["id"])
            or self.last_analysis_profile_id
            != condition_signature(self.conditions)
            or self.last_analysis_start is None
            or self.last_analysis_end is None
            or self.last_clean_date is None
        ):
            return None
        occurred_at = datetime.fromisoformat(str(event["occurred_at"]))
        precision = event_date_precision(event)
        if precision != self.last_clean_date_precision:
            return None
        if (
            occurred_at.date() != self.last_clean_date.date()
            if precision == DATE_PRECISION_DATE_ONLY
            else occurred_at != self.last_clean_date
        ):
            return None
        return self._learning_ranges_from_analysis(
            self.last_analysis_start,
            self.last_analysis_end,
            self.last_clean_date,
            date_precision=precision,
        )

    def _learning_event_selected(self) -> None:
        event = self._selected_learning_event()
        state = "normal" if event is not None and not self._learning_busy else "disabled"
        for button in (
            self.edit_learning_event_button,
            self.archive_learning_event_button,
            self.include_learning_event_button,
            self.recalculate_learning_button,
        ):
            button.configure(state=state)
        if event is None or self.current is None:
            self._selected_learning_event_id = None
            self._clear_learning_editor()
            return
        self._selected_learning_event_id = str(event["event_id"])
        profile = self._current_learning_profile() or {}
        evidence = profile.get("event_evidence", {}).get(
            self._selected_learning_event_id,
            {},
        )
        ranges = (
            evidence.get("ranges")
            if isinstance(evidence, Mapping)
            else None
        )
        if self.last_analysis_equipment_id != str(self.current["id"]):
            ranges = None
        elif not isinstance(ranges, Mapping):
            ranges = self._analysis_ranges_for_event(event)
        for key, variable in self.learning_range_vars.items():
            variable.set(
                str(ranges.get(key, ""))
                if isinstance(ranges, Mapping)
                else ""
            )
        included = bool(evidence.get("included", True))
        self.include_learning_event_button.configure(
            text="Exclude" if included else "Include"
        )
        self._show_learning_stats(
            evidence
            if self.last_analysis_equipment_id == str(self.current["id"])
            else None
        )

    def _show_learning_stats(self, evidence: Mapping[str, Any] | None) -> None:
        evidence = evidence or {}
        for side in ("dirty", "clean"):
            stats = evidence.get(f"{side}_stats", {})
            if not isinstance(stats, Mapping):
                stats = {}
            for key in (
                "count",
                "median",
                "average",
                "minimum",
                "maximum",
                "mad",
                "median_duty_mismatch_pct",
            ):
                value = stats.get(key)
                if key == "count":
                    text = f"{int(value):,}" if value is not None else "—"
                elif value is None:
                    text = "—"
                elif key == "median_duty_mismatch_pct":
                    text = f"{float(value):.2f}%"
                else:
                    text = f"{float(value):,.3f}"
                self.learning_stats_vars[f"{side}_{key}"].set(text)

    def _pick_learning_range(self, variable: tk.StringVar, title: str) -> None:
        dialog = DateTimeDialog(self, title=title, value=variable.get())
        self.wait_window(dialog)
        if dialog.result is not None:
            variable.set(dialog.result)

    def _add_learning_event(self) -> None:
        if self.current is None:
            return
        dialog = CleaningEventDialog(
            self,
            initial_timestamp=self.clean_date_var.get(),
        )
        self.wait_window(dialog)
        if dialog.result is None:
            return
        event = self.learning_store.save_event(
            str(self.current["id"]),
            **dialog.result,
        )
        self.clean_date_var.set(
            str(event["occurred_at"])[:10]
            if event_date_precision(event) == DATE_PRECISION_DATE_ONLY
            else str(event["occurred_at"])
        )
        self._selected_learning_event_id = str(event["event_id"])
        self._refresh_learning_profile()
        ranges = self._analysis_ranges_for_event(event)
        if ranges is None:
            self.status_var.set(
                "Cleaning event saved. Run Analyze U with this cleaning date "
                "or time to prefill the Dirty and Clean evidence ranges."
            )
            return
        range_dialog = EvidenceRangeDialog(self, ranges)
        self.wait_window(range_dialog)
        if range_dialog.result is not None:
            for key, value in range_dialog.result.items():
                self.learning_range_vars[key].set(value)
            self._start_learning_calculation(force=True)

    def _edit_learning_event(self) -> None:
        if self.current is None:
            return
        event = self._selected_learning_event()
        if event is None:
            return
        dialog = CleaningEventDialog(self, event)
        self.wait_window(dialog)
        if dialog.result is None:
            return
        self.learning_store.save_event(
            str(self.current["id"]),
            event_id=str(event["event_id"]),
            **dialog.result,
        )
        self._refresh_learning_events()

    def _archive_learning_event(self) -> None:
        if self.current is None:
            return
        event = self._selected_learning_event()
        if event is None:
            return
        if not messagebox.askyesno(
            "Archive cleaning event",
            f"Archive {event['occurred_at']} from this exchanger's active history?",
            parent=self,
        ):
            return
        equipment_id = str(self.current["id"])
        self.learning_store.archive_event(equipment_id, str(event["event_id"]))
        self._selected_learning_event_id = None
        self._refresh_learning_profile()

    def _toggle_learning_event(self) -> None:
        if self.current is None:
            return
        event = self._selected_learning_event()
        profile = self._current_learning_profile()
        if event is None or profile is None:
            return
        evidence = profile.get("event_evidence", {}).get(event["event_id"], {})
        included = not bool(evidence.get("included", True))
        self.learning_store.set_event_included(
            str(self.current["id"]),
            str(profile["profile_id"]),
            str(event["event_id"]),
            included,
        )
        self.learning_store.recalculate(
            str(self.current["id"]),
            str(profile["profile_id"]),
            trigger=f"{'include' if included else 'exclude'}:{event['event_id']}",
        )
        self._refresh_learning_profile()

    def _validated_learning_ranges(self) -> dict[str, str]:
        ranges = {
            key: variable.get().strip()
            for key, variable in self.learning_range_vars.items()
        }
        parsed = {key: parse_datetime(value) for key, value in ranges.items()}
        if parsed["dirty_start"] >= parsed["dirty_end"]:
            raise ValueError("Dirty evidence end must be after its start.")
        if parsed["clean_start"] >= parsed["clean_end"]:
            raise ValueError("Clean evidence end must be after its start.")
        return {
            key: value.isoformat(sep=" ", timespec="seconds")
            for key, value in parsed.items()
        }

    def _learning_query_tags(
        self,
        item: Mapping[str, Any],
        conditions: Sequence[Condition],
    ) -> tuple[TagIdentity, ...]:
        result: list[TagIdentity] = []
        seen: set[tuple[str, str, str]] = set()
        for identity in (
            *equipment_identities(item),
            *(condition.identity for condition in conditions),
        ):
            if identity.key not in seen:
                result.append(identity)
                seen.add(identity.key)
        return tuple(result)

    def _start_learning_calculation(self, *, force: bool) -> None:
        if self.current is None or self._learning_busy:
            return
        event = self._selected_learning_event()
        profile = self._current_learning_profile()
        if event is None or profile is None:
            return
        try:
            ranges = self._validated_learning_ranges()
            item = self._collect_configuration()
        except ValueError as exc:
            messagebox.showwarning("U Reference Learning", str(exc), parent=self)
            return
        self._launch_learning_jobs(
            item,
            profile,
            ((event, ranges),),
            force=force,
            trigger=f"event:{event['event_id']}",
        )

    def _start_learning_all(self) -> None:
        if self.current is None or self._learning_busy:
            return
        profile = self._current_learning_profile()
        if profile is None:
            return
        try:
            item = self._collect_configuration()
        except ValueError as exc:
            messagebox.showwarning("U Reference Learning", str(exc), parent=self)
            return
        evidence_rows = profile.get("event_evidence", {})
        jobs: list[tuple[dict[str, Any], dict[str, str]]] = []
        for event in self.learning_store.events(str(self.current["id"])):
            evidence = (
                evidence_rows.get(event["event_id"], {})
                if isinstance(evidence_rows, Mapping)
                else {}
            )
            ranges = evidence.get("ranges") if isinstance(evidence, Mapping) else None
            if isinstance(ranges, Mapping):
                jobs.append((event, dict(ranges)))
        if jobs:
            self._launch_learning_jobs(
                item,
                profile,
                tuple(jobs),
                force=False,
                trigger="update_all",
            )
        else:
            self.status_var.set(
                "No evidence ranges are available. Run Analyze U with a "
                "cleaning date or date/time first."
            )

    def _launch_learning_jobs(
        self,
        item: dict[str, Any],
        profile: Mapping[str, Any],
        jobs: Sequence[tuple[Mapping[str, Any], Mapping[str, str]]],
        *,
        force: bool,
        trigger: str,
    ) -> None:
        try:
            sample_seconds = trend_interval_seconds(
                self.trend_interval_var.get()
            )
        except ValueError as exc:
            messagebox.showwarning("Data interval", str(exc), parent=self)
            return
        self._learning_busy = True
        for button in (
            self.recalculate_learning_button,
            self.recalculate_all_learning_button,
            self.apply_learning_button,
        ):
            button.configure(state="disabled")
        self.status_var.set(
            f"Calculating U-reference evidence for {len(jobs)} cleaning event(s)…"
        )
        threading.Thread(
            target=self._learning_worker,
            args=(
                item,
                dict(profile),
                tuple((dict(event), dict(ranges)) for event, ranges in jobs),
                force,
                trigger,
                sample_seconds,
            ),
            daemon=True,
        ).start()

    def _learning_worker(
        self,
        item: dict[str, Any],
        profile: dict[str, Any],
        jobs: tuple[tuple[dict[str, Any], dict[str, str]], ...],
        force: bool,
        trigger: str,
        sample_seconds: int = DEFAULT_TREND_INTERVAL_SECONDS,
    ) -> None:
        repository = HistorianRepository(SOURCES["live"])
        results: list[tuple[str, dict[str, Any]]] = []
        try:
            conditions = conditions_from_payload(profile.get("conditions", []))
            tags = self._learning_query_tags(item, conditions)
            existing_rows = profile.get("event_evidence", {})
            for event, ranges in jobs:
                event_id = str(event["event_id"])
                fingerprint = evidence_fingerprint(
                    item,
                    conditions,
                    ranges,
                    sample_seconds=sample_seconds,
                )
                existing = (
                    existing_rows.get(event_id, {})
                    if isinstance(existing_rows, Mapping)
                    else {}
                )
                if (
                    not force
                    and isinstance(existing, Mapping)
                    and existing.get("fingerprint") == fingerprint
                    and existing.get("dirty_stats", {}).get("count", 0)
                    and existing.get("clean_stats", {}).get("count", 0)
                ):
                    results.append((event_id, dict(existing)))
                    continue
                side_requests: dict[str, QueryRequest] = {}
                for side in ("dirty", "clean"):
                    side_requests[side] = QueryRequest(
                        selected_tags=tags,
                        conditions=conditions,
                        start=parse_datetime(str(ranges[f"{side}_start"])),
                        end=parse_datetime(str(ranges[f"{side}_end"])),
                        sample_seconds=sample_seconds,
                    )
                repository.preload(
                    QueryRequest(
                        selected_tags=tags,
                        conditions=conditions,
                        start=min(
                            request.start
                            for request in side_requests.values()
                        ),
                        end=max(
                            request.end
                            for request in side_requests.values()
                        ),
                        sample_seconds=sample_seconds,
                    )
                )
                side_stats: dict[str, Any] = {}
                for side in ("dirty", "clean"):
                    rows: list[tuple[object, ...]] = []
                    with repository.stream(side_requests[side]) as cursor:
                        while batch := cursor.fetchmany(FETCH_BATCH_SIZE):
                            rows.extend(batch)
                    samples = calculate_series(item, rows, self.profiles)
                    side_stats[f"{side}_stats"] = evidence_statistics(samples)
                results.append(
                    (
                        event_id,
                        {
                            "included": bool(existing.get("included", True)),
                            "ranges": dict(ranges),
                            "fingerprint": fingerprint,
                            "calculated_at": datetime.now().isoformat(
                                timespec="seconds"
                            ),
                            **side_stats,
                        },
                    )
                )
        except Exception as exc:  # noqa: BLE001
            self.after(0, lambda error=exc: self._learning_failed(error))
            return
        finally:
            repository.close()
        self.after(
            0,
            lambda: self._learning_complete(
                str(item["id"]),
                str(profile["profile_id"]),
                results,
                trigger,
            ),
        )

    def _learning_failed(self, error: Exception) -> None:
        self._learning_busy = False
        self.status_var.set("U Reference Learning calculation failed.")
        self._refresh_learning_profile()
        messagebox.showerror("U Reference Learning", str(error), parent=self)

    def _learning_complete(
        self,
        equipment_id: str,
        profile_id: str,
        results: Sequence[tuple[str, Mapping[str, Any]]],
        trigger: str,
    ) -> None:
        for event_id, evidence in results:
            self.learning_store.save_evidence(
                equipment_id,
                profile_id,
                event_id,
                evidence,
            )
        recommendation = self.learning_store.recalculate(
            equipment_id,
            profile_id,
            trigger=trigger,
        )
        self._learning_busy = False
        eligibility = candidate_eligibility(recommendation)
        self.status_var.set(
            "U reference evidence saved. "
            + str(eligibility["eligibility_reason"])
        )
        self._refresh_learning_profile()

    def _refresh_learning_recommendation(self) -> None:
        if self.current is None:
            return
        profile = self._current_learning_profile()
        if profile is None:
            return
        current = profile.get("current_recommendation")
        eligibility = candidate_eligibility(
            current if isinstance(current, Mapping) else None
        )
        if (
            isinstance(current, Mapping)
            and current.get("clean_u") is not None
            and current.get("dirty_u") is not None
        ):
            self.learning_suggestion_var.set(
                f"Clean U {float(current['clean_u']):,.3f}  •  "
                f"Dirty U {float(current['dirty_u']):,.3f}"
            )
        else:
            self.learning_suggestion_var.set("No suggested values yet")
        self.learning_previous_var.set("")
        applied = profile.get("applied")
        already_in_use = (
            isinstance(applied, Mapping)
            and isinstance(current, Mapping)
            and str(applied.get("revision_id") or "")
            == str(current.get("revision_id") or "")
        )
        self.learning_eligibility_var.set(
            "Already in use — no change to apply."
            if already_in_use
            else str(eligibility["eligibility_reason"])
        )
        if isinstance(applied, Mapping):
            self.learning_applied_var.set(
                f"Clean U {_fmt(applied.get('clean_u'), 3)}  •  "
                f"Dirty U {_fmt(applied.get('dirty_u'), 3)}\n"
                "Applied "
                + str(applied.get("applied_at") or "date unavailable").replace(
                    "T", " "
                )
            )
        else:
            self.learning_applied_var.set(
                f"Clean U {_fmt(self.current.get('clean_u'), 3)}  •  "
                f"Dirty U {_fmt(self.current.get('dirty_u'), 3)}\n"
                "Exchanger defaults — no learned values implemented"
            )
        self.apply_learning_button.configure(
            state=(
                "normal"
                if (
                    bool(eligibility["eligible"])
                    and not self._learning_busy
                    and not already_in_use
                )
                else "disabled"
            )
        )
        self.learning_history_tree.delete(
            *self.learning_history_tree.get_children()
        )
        implementation_history = self.learning_store.implementation_history(
            str(self.current["id"]),
            self.conditions,
        )
        self.last_implementation_history = tuple(implementation_history)
        history_state = "normal" if implementation_history else "disabled"
        self.learning_customize_button.configure(state=history_state)
        self.learning_export_button.configure(state=history_state)
        for index, row in enumerate(reversed(implementation_history)):
            self.learning_history_tree.insert(
                "",
                "end",
                iid=str(index),
                values=(
                    str(row.get("applied_at") or "").replace("T", " "),
                    _fmt(row.get("clean_u"), 3),
                    _fmt(row.get("dirty_u"), 3),
                ),
            )
        self._draw_learning_history(implementation_history)

    def _learning_chart_visibility_changed(self) -> None:
        self._draw_learning_history(self.last_implementation_history)

    def _implementation_plot_data(
        self,
    ) -> tuple[tuple[TagIdentity, ...], tuple[tuple[object, ...], ...]]:
        equipment_id = str((self.current or {}).get("id", "U-value"))
        units = "Btu/hr-ft\u00b2-\u00b0F"
        clean_tag = TagIdentity(
            tag="Implemented Clean U",
            server="LENZ",
            map_name="IMPLEMENTED_CLEAN_U",
            area=equipment_id,
            description="Clean U reference actually used by LENZ",
            units=units,
            source_kind="u_value",
        )
        dirty_tag = TagIdentity(
            tag="Implemented Dirty U",
            server="LENZ",
            map_name="IMPLEMENTED_DIRTY_U",
            area=equipment_id,
            description="Dirty U reference actually used by LENZ",
            units=units,
            source_kind="u_value",
        )
        rows: list[tuple[object, ...]] = []
        for item in self.last_implementation_history:
            try:
                timestamp = datetime.fromisoformat(str(item["applied_at"]))
                clean_u = float(item["clean_u"])
                dirty_u = float(item["dirty_u"])
            except (KeyError, TypeError, ValueError):
                continue
            for tag, value in ((clean_tag, clean_u), (dirty_tag, dirty_u)):
                rows.append(
                    (
                        timestamp,
                        tag.tag,
                        value,
                        tag.units,
                        tag.area,
                        tag.description,
                        tag.server,
                        tag.map_name,
                        timestamp,
                    )
                )
        return (clean_tag, dirty_tag), tuple(rows)

    def _open_learning_custom_chart(self) -> None:
        tags, rows = self._implementation_plot_data()
        if not rows:
            return
        if (
            self.learning_plot_window is not None
            and self.learning_plot_window.winfo_exists()
        ):
            self.learning_plot_window.deiconify()
            self.learning_plot_window.lift()
            return
        selected = tuple(
            tag
            for tag, visible in zip(
                tags,
                (
                    self.learning_show_clean_var.get(),
                    self.learning_show_dirty_var.get(),
                ),
            )
            if visible
        )
        if not selected:
            selected = (tags[0],)
        self.learning_plot_options = replace(
            self.learning_plot_options,
            legend=(
                self.learning_plot_options.legend
                if self.show_chart_legends_var.get()
                else "None"
            ),
        )
        excel_tags = self.learning_excel_tags or tags
        timestamps = [row[0] for row in rows if isinstance(row[0], datetime)]
        self.learning_plot_window = PlotDialog(
            self,
            rows=rows,
            tags=tags,
            selected_tags=selected,
            chart_mode=self.learning_plot_mode,
            on_selection_changed=self._set_learning_plot_tags,
            on_mode_changed=self._set_learning_plot_mode,
            python_options=self.learning_plot_options,
            excel_selected_tags=excel_tags,
            excel_options=self.learning_excel_options,
            on_python_options_changed=self._set_learning_plot_options,
            on_excel_selection_changed=self._set_learning_excel_tags,
            on_excel_options_changed=self._set_learning_excel_options,
            range_start=min(timestamps),
            range_end=max(timestamps),
        )

    def _set_learning_plot_tags(
        self,
        tags: tuple[TagIdentity, ...],
    ) -> None:
        visible_maps = {tag.map_name for tag in tags}
        self.learning_show_clean_var.set("IMPLEMENTED_CLEAN_U" in visible_maps)
        self.learning_show_dirty_var.set("IMPLEMENTED_DIRTY_U" in visible_maps)
        if not visible_maps:
            self.learning_show_clean_var.set(True)
        self._draw_learning_history(self.last_implementation_history)

    def _set_learning_plot_mode(self, mode: str) -> None:
        self.learning_plot_mode = mode

    def _set_learning_plot_options(self, options: PythonPlotOptions) -> None:
        self.learning_plot_options = options
        self.show_chart_legends_var.set(options.legend != "None")
        self._chart_legend_visibility_changed()

    def _set_learning_excel_tags(
        self,
        tags: tuple[TagIdentity, ...],
    ) -> None:
        self.learning_excel_tags = tags

    def _set_learning_excel_options(self, options: ExcelPlotOptions) -> None:
        self.learning_excel_options = options

    def _close_learning_plot(self) -> None:
        if self.learning_plot_window is None:
            return
        try:
            if self.learning_plot_window.winfo_exists():
                self.learning_plot_window.destroy()
        except tk.TclError:
            pass
        self.learning_plot_window = None

    def _export_learning_history_csv(self) -> None:
        if not self.last_implementation_history or self.current is None:
            return
        destination = filedialog.asksaveasfilename(
            title="Export implemented Clean/Dirty U history",
            defaultextension=".csv",
            filetypes=(("CSV files", "*.csv"),),
            initialfile=f"{self.current['id']}_implemented_u_history.csv",
            parent=self,
        )
        if not destination:
            return
        path = Path(destination)
        with path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                ("applied_at", "clean_u", "dirty_u", "revision_id")
            )
            for item in self.last_implementation_history:
                writer.writerow(
                    (
                        item.get("applied_at", ""),
                        item.get("clean_u", ""),
                        item.get("dirty_u", ""),
                        item.get("revision_id", ""),
                    )
                )
        self.status_var.set(
            f"Exported {len(self.last_implementation_history):,} applied "
            f"Clean/Dirty U history row(s) to {path}"
        )

    def _draw_learning_history(
        self,
        history: Sequence[Mapping[str, Any]],
    ) -> None:
        axis = self.learning_history_axis
        axis.clear()
        axis.set_title("Implemented Clean/Dirty U history", fontsize=9)
        axis.set_ylabel("U", fontsize=8)
        axis.grid(True, alpha=0.2)
        numeric_history: list[tuple[datetime, Mapping[str, Any]]] = []
        for row in history:
            if row.get("clean_u") is None or row.get("dirty_u") is None:
                continue
            try:
                timestamp = datetime.fromisoformat(str(row["applied_at"]))
            except (KeyError, TypeError, ValueError):
                continue
            numeric_history.append((timestamp, row))
        if not numeric_history:
            axis.text(
                0.5,
                0.5,
                "No learned Clean/Dirty U values have been implemented",
                transform=axis.transAxes,
                ha="center",
                va="center",
                color="#52616d",
            )
            self.learning_history_canvas.draw_idle()
            return
        times = [timestamp for timestamp, _row in numeric_history]
        clean = [float(row["clean_u"]) for _timestamp, row in numeric_history]
        dirty = [float(row["dirty_u"]) for _timestamp, row in numeric_history]
        plotted = False
        if self.learning_show_clean_var.get():
            clean_line = axis.plot(
                times,
                clean,
                marker="o",
                linewidth=1.5,
                label="Clean U used",
                color="#2b9348",
            )[0]
            clean_line.set_gid("Clean U used")
            plotted = True
        if self.learning_show_dirty_var.get():
            dirty_line = axis.plot(
                times,
                dirty,
                marker="o",
                linewidth=1.5,
                label="Dirty U used",
                color="#c44536",
            )[0]
            dirty_line.set_gid("Dirty U used")
            plotted = True
        if not plotted:
            axis.text(
                0.5,
                0.5,
                "Select Clean U or Dirty U to show the history",
                transform=axis.transAxes,
                ha="center",
                va="center",
                color="#52616d",
            )
        if len(times) == 1:
            axis.set_xlim(
                times[0] - timedelta(days=1),
                times[0] + timedelta(days=1),
            )
        if plotted:
            axis.legend(loc="best", fontsize=7)
        self._apply_chart_legend_visibility()
        axis.tick_params(axis="both", labelsize=7)
        self.learning_history_canvas.draw_idle()

    def _apply_learning_setpoints(self) -> None:
        if self.current is None:
            return
        try:
            applied = self.learning_store.apply_current(
                str(self.current["id"]),
                self.conditions,
            )
        except ValueError as exc:
            messagebox.showwarning("U Reference Learning", str(exc), parent=self)
            return
        self._refresh_learning_recommendation()
        self.status_var.set(
            f"LENZ now uses Clean U {applied['clean_u']:.3f} and "
            f"Dirty U {applied['dirty_u']:.3f} for this condition profile only. "
            "Nothing was written to Aspen or the control system."
        )
        if (
            self.last_summary is not None
            and self.last_summary.median_u is not None
            and float(applied["clean_u"]) > 0
        ):
            self.metric_vars["clean"].set(
                f"{self.last_summary.median_u / float(applied['clean_u']) * 100:.1f}%"
            )
        if self.last_samples and self.last_summary is not None:
            item = self._collect_configuration()
            item = self._with_resolved_setpoints(item)
            self._draw_plot(
                item,
                self.last_samples,
                self.last_summary,
                self.last_clean_date,
            )

    def _with_resolved_setpoints(self, item: Mapping[str, Any]) -> dict[str, Any]:
        resolved = copy.deepcopy(dict(item))
        applied = self.learning_store.applied_setpoints(
            str(item["id"]),
            self.conditions,
        )
        if applied is not None:
            resolved["clean_u"], resolved["dirty_u"] = applied
            resolved["_setpoint_source"] = "condition profile"
        else:
            resolved["_setpoint_source"] = "exchanger default"
        return resolved

    def _add_condition(self) -> None:
        if len(self.conditions) >= MAX_CONDITIONS:
            messagebox.showwarning(
                "Run conditions",
                f"At most {MAX_CONDITIONS} conditions may be used.",
                parent=self,
            )
            return
        initial = None
        selected = self.tag_tree.selection()
        if selected and self.current is not None:
            binding = self.current.get("tags", {}).get(selected[0], {})
            if binding.get("tag"):
                initial = binding_identity(binding)
        dialog = ConditionDialog(
            self,
            self.condition_tags,
            initial=initial,
            max_conditions=MAX_CONDITIONS - len(self.conditions),
        )
        self.wait_window(dialog)
        if dialog.result:
            self.conditions.extend(dialog.result)
            self._refresh_conditions()

    def _selected_condition_index(self) -> int | None:
        selected = self.condition_tree.selection()
        if not selected:
            return None
        try:
            index = int(selected[0])
        except (TypeError, ValueError):
            return None
        return index if 0 <= index < len(self.conditions) else None

    def _condition_selection_changed(self) -> None:
        state = "normal" if self._selected_condition_index() is not None else "disabled"
        self.edit_condition_button.configure(state=state)
        self.remove_condition_button.configure(state=state)

    def _edit_condition(self) -> None:
        index = self._selected_condition_index()
        if index is None:
            messagebox.showwarning(
                "Run conditions",
                "Select the condition you want to edit.",
                parent=self,
            )
            return
        condition = self.conditions[index]
        tags = (*self.condition_tags, condition.identity)
        dialog = ConditionDialog(
            self,
            tags,
            initial=condition.identity,
            initial_conditions=(condition,),
            max_conditions=MAX_CONDITIONS - len(self.conditions) + 1,
        )
        self.wait_window(dialog)
        if dialog.result:
            self.conditions[index : index + 1] = dialog.result
            self._refresh_conditions(selected_index=index)

    def _remove_condition(self) -> None:
        index = self._selected_condition_index()
        if index is None:
            messagebox.showwarning(
                "Run conditions",
                "Select the condition you want to remove.",
                parent=self,
            )
            return
        del self.conditions[index]
        next_index = min(index, len(self.conditions) - 1)
        self._refresh_conditions(
            selected_index=next_index if next_index >= 0 else None
        )

    def _clear_conditions(self) -> None:
        self.conditions.clear()
        self._refresh_conditions()

    def _refresh_analysis_configs(
        self,
        selected_path: Path | None = None,
    ) -> None:
        equipment_id = (
            str(self.current["id"])
            if self.current is not None
            else None
        )
        self.saved_config_paths = (
            {
                label: path
                for label, path in list_u_value_configs(
                    current_saved_u_value_config_dir(),
                    equipment_id=equipment_id,
                ).items()
                if not is_no_saved_config(label)
            }
            if equipment_id
            else {}
        )
        self.saved_config_combo.configure(
            values=saved_config_selector_values(self.saved_config_paths)
        )
        target = selected_path or self.active_config_path
        selected_label = next(
            (
                label
                for label, path in self.saved_config_paths.items()
                if target is not None and path == target
            ),
            NO_SAVED_CONFIG_LABEL,
        )
        if (
            is_no_saved_config(selected_label)
            and self.saved_config_var.get() in self.saved_config_paths
        ):
            selected_label = self.saved_config_var.get()
        self.saved_config_var.set(selected_label)
        self._update_analysis_config_actions()

    def _selected_analysis_config_path(self) -> Path | None:
        return self.saved_config_paths.get(self.saved_config_var.get())

    def _saved_analysis_config_selection_changed(
        self,
        _event: tk.Event | None = None,
    ) -> None:
        if is_no_saved_config(self.saved_config_var.get()):
            self.active_config_path = None
        self._update_analysis_config_actions()

    def _update_analysis_config_actions(self) -> None:
        state = (
            "normal"
            if self._selected_analysis_config_path() is not None
            else "disabled"
        )
        for button in (
            self.load_analysis_config_button,
            self.update_analysis_config_button,
            self.delete_analysis_config_button,
        ):
            button.configure(state=state)

    def _current_analysis_config_payload(self, name: str) -> dict[str, Any]:
        if self.current is None:
            raise ValueError("Select an exchanger first.")
        start = parse_datetime(self.start_var.get())
        end = parse_datetime(self.end_var.get(), end_of_day=True)
        if end < start:
            raise ValueError("The start date must be before the end date.")
        if self.clean_date_var.get().strip():
            parse_datetime(self.clean_date_var.get())
        return u_value_config_payload(
            str(self.current["id"]),
            self.start_var.get(),
            self.end_var.get(),
            self.clean_date_var.get(),
            self.conditions,
            name=name,
            learning_profile_id=condition_signature(self.conditions),
            cleaning_event_id=self._selected_learning_event_id or "",
            sample_seconds=trend_interval_seconds(
                self.trend_interval_var.get()
            ),
        )

    @staticmethod
    def _write_analysis_config(path: Path, payload: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, indent=2) + "\n",
            encoding="utf-8",
        )

    def _save_analysis_config(self) -> None:
        name = simpledialog.askstring(
            "Save U-value configuration",
            "Configuration name:",
            parent=self,
        )
        if name is None:
            return
        try:
            if is_no_saved_config(name):
                raise ValueError(
                    f"{NO_SAVED_CONFIG_LABEL} is reserved for no selection. "
                    "Choose a different configuration name."
                )
            clean_name = name.strip()
            payload = self._current_analysis_config_payload(clean_name)
            path = next(
                (
                    candidate
                    for label, candidate in self.saved_config_paths.items()
                    if label.casefold() == clean_name.casefold()
                ),
                current_saved_u_value_config_dir()
                / u_value_config_filename(str(payload["equipment_id"]), clean_name),
            )
            if path.exists() and not messagebox.askyesno(
                "Replace configuration",
                f"A U-value configuration named {name!r} already exists. Replace it?",
                parent=self,
            ):
                return
            self._write_analysis_config(path, payload)
        except (OSError, ValueError) as exc:
            messagebox.showerror(
                "Save U-value configuration",
                str(exc),
                parent=self,
            )
            return
        self.active_config_path = path
        self._refresh_analysis_configs(path)
        self.status_var.set(f"Saved U-value configuration {clean_name!r}")

    def _update_analysis_config(self) -> None:
        path = self._selected_analysis_config_path()
        if path is None:
            messagebox.showwarning(
                "Update U-value configuration",
                "Choose a saved configuration first, or use Save as…",
                parent=self,
            )
            return
        name = self.saved_config_var.get()
        try:
            payload = self._current_analysis_config_payload(name)
            self._write_analysis_config(path, payload)
        except (OSError, ValueError) as exc:
            messagebox.showerror(
                "Update U-value configuration",
                str(exc),
                parent=self,
            )
            return
        self.active_config_path = path
        self._refresh_analysis_configs(path)
        self.status_var.set(f"Updated U-value configuration {name!r}")

    def _load_analysis_config(self) -> None:
        path = self._selected_analysis_config_path()
        if path is None:
            messagebox.showwarning(
                "Load U-value configuration",
                "Choose a saved configuration first.",
                parent=self,
            )
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            (
                equipment_id,
                start_text,
                end_text,
                clean_date_text,
                conditions,
            ) = parse_u_value_config(payload)
            self.catalog.get(equipment_id)
        except (OSError, json.JSONDecodeError, KeyError, ValueError) as exc:
            messagebox.showerror(
                "Load U-value configuration",
                f"Could not load the configuration:\n{exc}",
                parent=self,
            )
            return

        self.equipment_search_var.set("")
        self._refresh_equipment(equipment_id)
        self.equipment_tree.selection_set(equipment_id)
        self.equipment_tree.focus(equipment_id)
        self._equipment_selected()
        self.start_var.set(start_text)
        self.end_var.set(end_text)
        self.clean_date_var.set(clean_date_text)
        self.trend_interval_var.set(
            trend_interval_label(
                payload.get(
                    "sample_seconds",
                    DEFAULT_TREND_INTERVAL_SECONDS,
                )
            )
        )
        self.conditions = list(conditions)
        learning_config = payload.get("learning", {})
        self._selected_learning_event_id = (
            str(learning_config.get("cleaning_event_id") or "")
            if isinstance(learning_config, Mapping)
            else None
        ) or None
        self._refresh_conditions()
        self.notebook.select(0)
        self.active_config_path = path
        self._refresh_analysis_configs(path)
        self.status_var.set(
            f"Loaded {path.name}: {equipment_id} with "
            f"{len(conditions)} run condition(s)"
        )

    def _delete_analysis_config(self) -> None:
        path = self._selected_analysis_config_path()
        if path is None:
            messagebox.showwarning(
                "Delete U-value configuration",
                "Choose a saved configuration first.",
                parent=self,
            )
            return
        name = self.saved_config_var.get()
        if not messagebox.askyesno(
            "Delete U-value configuration",
            f"Delete the saved U-value configuration {name!r}?",
            parent=self,
        ):
            return
        try:
            path.unlink()
        except OSError as exc:
            messagebox.showerror(
                "Delete U-value configuration",
                str(exc),
                parent=self,
            )
            return
        if self.active_config_path == path:
            self.active_config_path = None
        self._refresh_analysis_configs()
        self.status_var.set(f"Deleted U-value configuration {name!r}")

    def _remember_time_range(self) -> None:
        pair = (
            self.start_var.get().strip(),
            self.end_var.get().strip(),
        )
        try:
            start = parse_datetime(pair[0])
            end = parse_datetime(pair[1], end_of_day=True)
        except ValueError:
            return
        if end < start:
            return
        if not self._time_range_history or self._time_range_history[-1] != pair:
            self._time_range_history.append(pair)
            del self._time_range_history[:-12]

    def _pick_datetime(
        self,
        variable: tk.StringVar,
        title: str,
        *,
        remember_range: bool = True,
    ) -> None:
        if remember_range:
            self._remember_time_range()
        dialog = DateTimeDialog(
            self,
            title=title,
            value=variable.get(),
        )
        self.wait_window(dialog)
        if dialog.result is not None:
            variable.set(dialog.result)

    def _use_recent_range(self, duration: timedelta) -> None:
        self._remember_time_range()
        start, end = recent_time_range(duration)
        self.start_var.set(start.strftime("%Y-%m-%d %H:%M:%S"))
        self.end_var.set(end.strftime("%Y-%m-%d %H:%M:%S"))
        self.status_var.set(
            f"Time range set to the last {duration.total_seconds() / 3600:g} hours"
            if duration < timedelta(days=2)
            else f"Time range set to the last {duration.days:g} days"
        )

    def _restore_time_range(self) -> None:
        if not self._time_range_history:
            messagebox.showwarning(
                "Undo time edit",
                "There is no earlier valid time range to restore yet.",
                parent=self,
            )
            return
        start, end = self._time_range_history.pop()
        self.start_var.set(start)
        self.end_var.set(end)
        self.status_var.set("Restored the previous valid time range")

    def _trend_interval_changed(self) -> None:
        if not self.last_samples:
            return
        self._close_custom_plot()
        self.last_samples = ()
        self.last_summary = None
        self.export_button.configure(state="disabled")
        self.customize_trends_button.configure(state="disabled")
        self._clear_plot()
        self.status_var.set(
            f"Data interval set to {self.trend_interval_var.get()}; "
            "run Analyze U to refresh trends and export data."
        )

    def _refresh_conditions(self, *, selected_index: int | None = None) -> None:
        self.condition_tree.delete(*self.condition_tree.get_children())
        for index, condition in enumerate(self.conditions):
            self.condition_tree.insert(
                "",
                "end",
                iid=str(index),
                values=(
                    condition.identity.tag,
                    condition.operator,
                    f"{condition.value:g}",
                    condition.identity.server,
                    condition.identity.map_name,
                ),
            )
        count = len(self.conditions)
        self.condition_count_var.set(
            "None — all operating points"
            if not count
            else f"{count} condition{'s' if count != 1 else ''} — all must be true"
        )
        self.clear_conditions_button.configure(
            state="normal" if count else "disabled"
        )
        if selected_index is not None and self.condition_tree.exists(
            str(selected_index)
        ):
            self.condition_tree.selection_set(str(selected_index))
            self.condition_tree.focus(str(selected_index))
        self._condition_selection_changed()
        self._refresh_learning_profile()

    def _run(self) -> None:
        if self._run_active:
            return
        try:
            item = self._collect_configuration()
            item = self._with_resolved_setpoints(item)
            status, issues = equipment_readiness(item)
            if issues:
                raise ValueError(
                    f"{status}: " + ", ".join(issues) + ". Open Equipment setup."
                )
            start = parse_datetime(self.start_var.get())
            end = parse_datetime(self.end_var.get(), end_of_day=True)
            if start >= end:
                raise ValueError("End must be after start.")
            if end - start > timedelta(days=180):
                raise ValueError("Choose a range of 180 days or less.")
            clean_text = self.clean_date_var.get().strip()
            clean_date = parse_datetime(clean_text) if clean_text else None
            clean_date_precision = (
                DATE_PRECISION_DATE_ONLY
                if clean_text and len(clean_text) == 10
                else DATE_PRECISION_EXACT_TIME
            )
            if clean_date is not None:
                self._learning_ranges_from_analysis(
                    start,
                    end,
                    clean_date,
                    date_precision=clean_date_precision,
                )
            request = _build_u_value_query_request(
                item,
                self.conditions,
                start=start,
                end=end,
                sample_seconds=trend_interval_seconds(
                    self.trend_interval_var.get()
                ),
            )
        except ValueError as exc:
            messagebox.showwarning("Analyze U", str(exc), parent=self)
            return
        self._run_cancel_requested.clear()
        self._run_active = True
        self.run_button.configure(state="disabled")
        self.cancel_run_button.configure(state="normal")
        self.export_button.configure(state="disabled")
        self.trend_interval_combo.configure(state="disabled")
        self.status_var.set("Reading historian values and applying run conditions…")
        threading.Thread(
            target=self._run_worker,
            args=(item, request, clean_date, clean_date_precision),
            daemon=True,
        ).start()

    def _run_worker(
        self,
        item: dict[str, Any],
        request: QueryRequest,
        clean_date: datetime | None,
        clean_date_precision: str = DATE_PRECISION_EXACT_TIME,
    ) -> None:
        repository = HistorianRepository(SOURCES["live"])
        with self._run_repository_lock:
            self._run_repository = repository
        try:
            repository.begin_operation()
            if self._run_cancel_requested.is_set():
                repository.cancel_active_operation()
                repository.check_cancelled()

            def report_progress(block: int, total: int) -> None:
                try:
                    self.after(
                        0,
                        lambda: self.status_var.set(
                            f"Reading historian block {block} of {total}…"
                        ),
                    )
                except tk.TclError:
                    pass

            rows = read_u_value_rows(
                repository,
                request,
                progress_callback=report_progress,
            )
            try:
                self.after(
                    0,
                    lambda: self.status_var.set(
                        "Applying run conditions and calculating U…"
                    ),
                )
            except tk.TclError:
                pass
            diagnostics: dict[str, int] = {}
            samples = calculate_series(
                item,
                rows,
                self.profiles,
                diagnostics=diagnostics,
            )
            clean_u = item.get("clean_u")
            summary = summarize_samples(
                samples,
                clean_date=clean_date,
                clean_u=float(clean_u) if clean_u is not None else None,
            )
            repository.check_cancelled()
        except Exception as exc:
            if self._run_cancel_requested.is_set() and not isinstance(
                exc, QueryCancelledError
            ):
                exc = QueryCancelledError("The U-value analysis was cancelled.")
            self.after(0, lambda error=exc: self._run_failed(error))
            return
        finally:
            repository.close()
            with self._run_repository_lock:
                if self._run_repository is repository:
                    self._run_repository = None
        self.after(
            0,
            lambda: self._run_complete(
                item,
                samples,
                summary,
                clean_date,
                request.start,
                request.end,
                request.conditions,
                diagnostics.get("rejected_glycerine_percent", 0),
                analysis_sample_seconds=request.sample_seconds,
                clean_date_precision=clean_date_precision,
            ),
        )

    def _run_failed(self, error: Exception) -> None:
        self._run_active = False
        self._run_cancel_requested.clear()
        self.cancel_run_button.configure(state="disabled")
        self.run_button.configure(state="normal")
        self.trend_interval_combo.configure(state="normal")
        if isinstance(error, QueryCancelledError):
            self.export_button.configure(
                state="normal" if self.last_samples else "disabled"
            )
            self.customize_trends_button.configure(
                state="normal" if self.last_samples else "disabled"
            )
            self.status_var.set("U-value analysis cancelled.")
            return
        self._close_custom_plot()
        self.export_button.configure(state="disabled")
        self.customize_trends_button.configure(state="disabled")
        self.last_samples = ()
        self.last_summary = None
        self.last_clean_date = None
        self.last_clean_date_precision = DATE_PRECISION_EXACT_TIME
        self.last_analysis_equipment_id = None
        self.last_analysis_profile_id = None
        self.last_analysis_start = None
        self.last_analysis_end = None
        self.last_analysis_item = None
        self.last_rejected_glycerine_percent = 0
        for variable in self.metric_vars.values():
            variable.set("—")
        self._clear_plot()
        self._clear_duty_reconciliation()
        self.status_var.set("Analysis failed. Previous results were cleared.")
        messagebox.showerror("Analyze U", str(error), parent=self)

    def _cancel_run(self) -> None:
        if not self._run_active:
            return
        self._run_cancel_requested.set()
        self.cancel_run_button.configure(state="disabled")
        self.status_var.set("Cancelling the U-value historian read…")
        with self._run_repository_lock:
            repository = self._run_repository
        if repository is not None:
            repository.cancel_active_operation()

    def _prefill_learning_from_analysis(
        self,
        item: Mapping[str, Any],
        samples: Sequence[UValueSample],
        start: datetime,
        end: datetime,
        cleaning_date: datetime,
        conditions: Sequence[Condition],
        *,
        sample_seconds: int = DEFAULT_TREND_INTERVAL_SECONDS,
        date_precision: str = DATE_PRECISION_EXACT_TIME,
    ) -> bool:
        equipment_id = str(item["id"])
        ranges = self._learning_ranges_from_analysis(
            start,
            end,
            cleaning_date,
            date_precision=date_precision,
        )
        occurred_at = cleaning_date.isoformat(sep=" ", timespec="seconds")
        event = next(
            (
                row
                for row in self.learning_store.events(equipment_id)
                if event_date_precision(row) == date_precision
                and (
                    datetime.fromisoformat(str(row["occurred_at"])).date()
                    == cleaning_date.date()
                    if date_precision == DATE_PRECISION_DATE_ONLY
                    else datetime.fromisoformat(str(row["occurred_at"]))
                    == cleaning_date
                )
            ),
            None,
        )
        if event is None:
            event = self.learning_store.save_event(
                equipment_id,
                occurred_at=occurred_at,
                date_precision=date_precision,
                notes="Added from Analyze U",
            )
        profile = self.learning_store.get_or_create_profile(
            equipment_id,
            conditions,
        )
        event_id = str(event["event_id"])
        existing = profile.get("event_evidence", {}).get(event_id, {})
        if not isinstance(existing, Mapping):
            existing = {}
        if date_precision == DATE_PRECISION_DATE_ONLY:
            cleaning_day_start = datetime.combine(
                cleaning_date.date(),
                datetime.min.time(),
            )
            next_day_start = cleaning_day_start + timedelta(days=1)
            dirty_samples = tuple(
                sample for sample in samples if sample.timestamp < cleaning_day_start
            )
            clean_samples = tuple(
                sample for sample in samples if sample.timestamp >= next_day_start
            )
        else:
            dirty_samples = tuple(
                sample for sample in samples if sample.timestamp < cleaning_date
            )
            clean_samples = tuple(
                sample for sample in samples if sample.timestamp >= cleaning_date
            )
        evidence = {
            "included": bool(existing.get("included", True)),
            "ranges": ranges,
            "fingerprint": evidence_fingerprint(
                item,
                conditions,
                ranges,
                sample_seconds=sample_seconds,
            ),
            "calculated_at": datetime.now().isoformat(timespec="seconds"),
            "dirty_stats": evidence_statistics(dirty_samples),
            "clean_stats": evidence_statistics(clean_samples),
        }
        changed = any(
            existing.get(key) != evidence.get(key)
            for key in (
                "included",
                "ranges",
                "fingerprint",
                "dirty_stats",
                "clean_stats",
            )
        )
        recommendation: Mapping[str, Any] | None = None
        if changed:
            self.learning_store.save_evidence(
                equipment_id,
                str(profile["profile_id"]),
                event_id,
                evidence,
            )
            recommendation = self.learning_store.recalculate(
                equipment_id,
                str(profile["profile_id"]),
                trigger=f"analyze_u:{event_id}",
            )
        else:
            stored_profile = self.learning_store.profile(
                equipment_id,
                conditions,
            )
            if stored_profile is not None:
                current = stored_profile.get("current_recommendation")
                if isinstance(current, Mapping):
                    recommendation = current
        self._selected_learning_event_id = event_id
        self._refresh_learning_profile()
        return recommendation is not None

    def _run_complete(
        self,
        item: Mapping[str, Any],
        samples: tuple[UValueSample, ...],
        summary: UValueSummary,
        clean_date: datetime | None,
        analysis_start: datetime | None = None,
        analysis_end: datetime | None = None,
        analysis_conditions: Sequence[Condition] | None = None,
        rejected_glycerine_percent: int = 0,
        *,
        analysis_sample_seconds: int = DEFAULT_TREND_INTERVAL_SECONDS,
        clean_date_precision: str = DATE_PRECISION_EXACT_TIME,
    ) -> None:
        self._close_custom_plot()
        self._run_active = False
        self._run_cancel_requested.clear()
        self.cancel_run_button.configure(state="disabled")
        self.run_button.configure(state="normal")
        self.trend_interval_combo.configure(state="normal")
        self.last_samples = samples
        self.last_summary = summary
        self.last_clean_date = clean_date
        self.last_clean_date_precision = clean_date_precision
        self.last_rejected_glycerine_percent = rejected_glycerine_percent
        self.last_analysis_equipment_id = str(item["id"])
        completed_conditions = tuple(
            self.conditions
            if analysis_conditions is None
            else analysis_conditions
        )
        self.last_analysis_profile_id = condition_signature(
            completed_conditions
        )
        self.last_analysis_start = analysis_start
        self.last_analysis_end = analysis_end
        self.last_sample_seconds = trend_interval_seconds(
            analysis_sample_seconds
        )
        self.last_analysis_item = copy.deepcopy(dict(item))
        learning_suggestion_ready = False
        if (
            clean_date is not None
            and analysis_start is not None
            and analysis_end is not None
        ):
            learning_suggestion_ready = self._prefill_learning_from_analysis(
                item,
                samples,
                analysis_start,
                analysis_end,
                clean_date,
                completed_conditions,
                sample_seconds=self.last_sample_seconds,
                date_precision=clean_date_precision,
            )
        else:
            self._selected_learning_event_id = None
            self._clear_learning_editor()
        self.metric_vars["median"].set(_fmt(summary.median_u))
        self.metric_vars["clean"].set(
            "—"
            if summary.percent_of_clean is None
            else f"{summary.percent_of_clean:.1f}%"
        )
        self.metric_vars["improvement"].set(
            "—"
            if summary.improvement_pct is None
            else f"{summary.improvement_pct:+.1f}%"
        )
        self.metric_vars["balance"].set(
            "—"
            if summary.median_energy_balance_pct is None
            else f"{summary.median_energy_balance_pct:.1f}%"
        )
        self.metric_vars["samples"].set(f"{summary.sample_count:,}")
        self._draw_plot(item, samples, summary, clean_date)
        self._update_duty_reconciliation(item=item, samples=samples)
        self.notebook.select(self.trends_tab)
        rejection_notice = ""
        if rejected_glycerine_percent:
            point_label = (
                "point" if rejected_glycerine_percent == 1 else "points"
            )
            warning_label = (
                " Warning:" if rejected_glycerine_percent >= 10 else ""
            )
            rejection_notice = (
                f"{warning_label} {rejected_glycerine_percent:,} historian "
                f"{point_label} with glycerine % outside 0–100 "
                f"{'was' if rejected_glycerine_percent == 1 else 'were'} excluded."
            )
        if samples:
            self.export_button.configure(state="normal")
            self.customize_trends_button.configure(state="normal")
            self.status_var.set(
                f"Calculated {len(samples):,} valid U points. "
                f"Interval: {trend_interval_label(self.last_sample_seconds)}. "
                "Points with missing tags, temperature cross, or invalid properties were excluded."
                + rejection_notice
                + (
                    " U-reference evidence and eligibility were updated."
                    if learning_suggestion_ready
                    else (
                        " U-reference ranges were filled; both sides "
                        "need valid U points for a candidate."
                        if clean_date is not None
                        else ""
                    )
                )
            )
        else:
            self.customize_trends_button.configure(state="disabled")
            self.status_var.set(
                "No valid U points. Check tag coverage, units, temperatures, "
                "Cp, and run conditions."
                + rejection_notice
            )

    def _trend_visibility_changed(self, changed_chart: str) -> None:
        show_u = self.show_u_chart_var.get()
        show_balance = self.show_balance_chart_var.get()
        if not show_u and not show_balance:
            if changed_chart == "u":
                self.show_balance_chart_var.set(True)
            else:
                self.show_u_chart_var.set(True)
        self._apply_trend_visibility()
        self.canvas.draw_idle()

    def _rolling_average_window(self, *, warn: bool = False) -> int | None:
        try:
            value = int(self.rolling_average_samples_var.get())
        except (tk.TclError, TypeError, ValueError):
            value = 0
        if 2 <= value <= 500:
            return value
        if warn:
            messagebox.showwarning(
                "Rolling average",
                "Enter a rolling-average window from 2 to 500 samples.",
                parent=self,
            )
            self.rolling_average_spinbox.focus_set()
        return None

    def _trend_display_changed(self) -> None:
        if (
            self.show_rolling_average_var.get()
            and self._rolling_average_window(warn=True) is None
        ):
            return
        if self.last_samples and self.last_summary is not None and self.current:
            self._draw_plot(
                self.current,
                self.last_samples,
                self.last_summary,
                self.last_clean_date,
            )

    def _chart_legend_visibility_changed(self) -> None:
        self._apply_chart_legend_visibility()
        for canvas_name in ("canvas", "learning_history_canvas"):
            canvas = getattr(self, canvas_name, None)
            if canvas is not None:
                canvas.draw_idle()

    def _apply_chart_legend_visibility(self) -> None:
        visible = self.show_chart_legends_var.get()
        for axis_name in ("u_axis", "balance_axis", "learning_history_axis"):
            axis = getattr(self, axis_name, None)
            if axis is None:
                continue
            legend = axis.get_legend()
            if legend is not None:
                legend.set_visible(visible)

    def _apply_trend_visibility(self) -> None:
        show_u = self.show_u_chart_var.get()
        show_balance = self.show_balance_chart_var.get()
        self.u_axis.set_visible(show_u)
        self.balance_axis.set_visible(show_balance)
        if show_u and show_balance:
            self.u_axis.set_subplotspec(self.trend_grid[0, 0])
            self.balance_axis.set_subplotspec(self.trend_grid[1, 0])
        elif show_u:
            self.u_axis.set_subplotspec(self.trend_grid[:, 0])
        else:
            self.balance_axis.set_subplotspec(self.trend_grid[:, 0])
        self.u_axis.tick_params(labelbottom=show_u and not show_balance)
        self.u_axis.set_xlabel("Plant time" if show_u and not show_balance else "")
        self.balance_axis.set_xlabel("Plant time" if show_balance else "")
        self.u_axis.set_title(self._trend_chart_title)
        self.balance_axis.set_title(
            self._trend_chart_title if show_balance and not show_u else ""
        )

    def _clear_plot(self) -> None:
        self.u_axis.clear()
        self.balance_axis.clear()
        self._trend_chart_title = "U-value trend"
        self.u_axis.set_ylabel("U (Btu/hr-ft²-°F)")
        self.balance_axis.set_ylabel("Duty mismatch (%)")
        self.u_axis.grid(True, alpha=0.2)
        self.balance_axis.grid(True, alpha=0.2)
        self._apply_trend_visibility()
        self.canvas.draw_idle()

    def _draw_plot(
        self,
        item: Mapping[str, Any],
        samples: tuple[UValueSample, ...],
        summary: UValueSummary,
        clean_date: datetime | None,
    ) -> None:
        self._clear_plot()
        if not samples:
            self.u_axis.text(
                0.5,
                0.5,
                "No valid U points",
                transform=self.u_axis.transAxes,
                ha="center",
                va="center",
                color="#52616d",
            )
            self.canvas.draw_idle()
            return
        step = max(1, len(samples) // 5000)
        plotted = samples[::step]
        times = [item.timestamp for item in plotted]
        u_values = [item.u_value for item in plotted]
        show_average = self.show_rolling_average_var.get()
        rolling_window = self._rolling_average_window() or 15
        u_points = tuple(zip(times, u_values))
        u_segments = (
            (u_points,)
            if self.connect_discontinuities_var.get()
            else split_trend_segments(u_points)
        )
        u_raw_label = "Calculated U raw" if show_average else "Calculated U"
        u_average_label = f"{rolling_window}-sample rolling average"
        for segment_index, segment in enumerate(u_segments):
            u_raw_line = self.u_axis.plot(
                [point[0] for point in segment],
                [point[1] for point in segment],
                color="#348aa7",
                linewidth=0.8 if show_average else 1.5,
                alpha=0.35 if show_average else 0.95,
                label=u_raw_label if segment_index == 0 else "_nolegend_",
            )[0]
            u_raw_line.set_gid(u_raw_label)
            if show_average:
                averaged = rolling_average_points(segment, rolling_window)
                u_average_line = self.u_axis.plot(
                    [point[0] for point in averaged],
                    [point[1] for point in averaged],
                    color="#0b6275",
                    linewidth=2.0,
                    label=(
                        u_average_label if segment_index == 0 else "_nolegend_"
                    ),
                )[0]
                u_average_line.set_gid(u_average_label)
        clean_u = item.get("clean_u")
        dirty_u = item.get("dirty_u")
        if clean_u is not None:
            self.u_axis.axhline(
                float(clean_u),
                color="#2b9348",
                linestyle="--",
                linewidth=1.3,
                label="Clean U reference",
            )
        if dirty_u is not None:
            self.u_axis.axhline(
                float(dirty_u),
                color="#c44536",
                linestyle=":",
                linewidth=1.3,
                label="Dirty U reference",
            )
        if clean_date is not None:
            self.u_axis.axvline(
                clean_date,
                color="#7b2cbf",
                linewidth=1.5,
                label="Cleaning date",
            )
            self.balance_axis.axvline(clean_date, color="#7b2cbf", linewidth=1.5)
        plotted_start = times[0]
        plotted_end = times[-1]
        history_label_used = False
        for event in self.learning_store.events(str(item.get("id", ""))):
            try:
                event_time = datetime.fromisoformat(str(event["occurred_at"]))
            except (KeyError, TypeError, ValueError):
                continue
            if event_time < plotted_start or event_time > plotted_end:
                continue
            if clean_date is not None and event_time == clean_date:
                continue
            self.u_axis.axvline(
                event_time,
                color="#7b2cbf",
                linestyle="--",
                linewidth=1.0,
                alpha=0.7,
                label="Cleaning history" if not history_label_used else None,
            )
            self.balance_axis.axvline(
                event_time,
                color="#7b2cbf",
                linestyle="--",
                linewidth=1.0,
                alpha=0.7,
            )
            history_label_used = True
        if summary.before_median_u is not None:
            self.u_axis.axhline(
                summary.before_median_u,
                color="#6c757d",
                linewidth=1.0,
                alpha=0.8,
                label="Before median",
            )
        if summary.after_median_u is not None:
            self.u_axis.axhline(
                summary.after_median_u,
                color="#f4a261",
                linewidth=1.0,
                alpha=0.9,
                label="After median",
            )
        balance_points = [
            point for point in plotted if point.energy_balance_pct is not None
        ]
        if balance_points:
            balance_series = tuple(
                (point.timestamp, float(point.energy_balance_pct))
                for point in balance_points
            )
            balance_segments = (
                (balance_series,)
                if self.connect_discontinuities_var.get()
                else split_trend_segments(balance_series)
            )
            balance_raw_label = (
                "Duty mismatch raw" if show_average else "Duty mismatch"
            )
            balance_average_label = f"{rolling_window}-sample rolling average"
            for segment_index, segment in enumerate(balance_segments):
                balance_raw_line = self.balance_axis.plot(
                    [point[0] for point in segment],
                    [point[1] for point in segment],
                    color="#e76f51",
                    linewidth=0.8 if show_average else 1.5,
                    alpha=0.45 if show_average else 0.95,
                    label=(
                        balance_raw_label if segment_index == 0 else "_nolegend_"
                    ),
                )[0]
                balance_raw_line.set_gid(balance_raw_label)
                if show_average:
                    averaged = rolling_average_points(
                        segment,
                        rolling_window,
                    )
                    balance_average_line = self.balance_axis.plot(
                        [point[0] for point in averaged],
                        [point[1] for point in averaged],
                        color="#9c422a",
                        linewidth=2.0,
                        label=(
                            balance_average_label
                            if segment_index == 0
                            else "_nolegend_"
                        ),
                    )[0]
                    balance_average_line.set_gid(balance_average_label)
            self.balance_axis.axhline(
                20,
                color="#c44536",
                linestyle="--",
                linewidth=1,
                label="20% review threshold",
            )
            self.balance_axis.legend(loc="upper right", fontsize=8)
        else:
            self.balance_axis.text(
                0.5,
                0.5,
                "One-side duty: energy balance not available",
                transform=self.balance_axis.transAxes,
                ha="center",
                va="center",
                color="#52616d",
            )
        self._trend_chart_title = f"{item['id']} — {item.get('service', '')}"
        self.u_axis.legend(loc="best", fontsize=8, ncol=2)
        self._apply_chart_legend_visibility()
        self.figure.autofmt_xdate()
        self._apply_trend_visibility()
        self.canvas.draw_idle()

    def _custom_plot_data(
        self,
    ) -> tuple[tuple[TagIdentity, ...], tuple[tuple[object, ...], ...]]:
        if not self.last_samples or self.current is None:
            return (), ()
        equipment_id = str(self.current.get("id", "U-value"))
        u_tag = TagIdentity(
            tag=f"{equipment_id} U",
            server="LENZ",
            map_name="U_VALUE",
            area=equipment_id,
            description="Calculated heat-exchanger U-value",
            units="Btu/hr-ft²-°F",
            source_kind="u_value",
        )
        balance_tag = TagIdentity(
            tag=f"{equipment_id} duty mismatch",
            server="LENZ",
            map_name="DUTY_MISMATCH",
            area=equipment_id,
            description="Calculated hot/cold duty mismatch",
            units="%",
            source_kind="u_value",
        )
        rows: list[tuple[object, ...]] = []
        for sample in self.last_samples:
            rows.append(
                (
                    sample.timestamp,
                    u_tag.tag,
                    sample.u_value,
                    u_tag.units,
                    u_tag.area,
                    u_tag.description,
                    u_tag.server,
                    u_tag.map_name,
                    sample.timestamp,
                )
            )
            if sample.energy_balance_pct is not None:
                rows.append(
                    (
                        sample.timestamp,
                        balance_tag.tag,
                        sample.energy_balance_pct,
                        balance_tag.units,
                        balance_tag.area,
                        balance_tag.description,
                        balance_tag.server,
                        balance_tag.map_name,
                        sample.timestamp,
                    )
                )
        return (u_tag, balance_tag), tuple(rows)

    def _open_custom_charts(self) -> None:
        tags, rows = self._custom_plot_data()
        if not tags or not rows:
            return
        if (
            self.custom_plot_window is not None
            and self.custom_plot_window.winfo_exists()
        ):
            self.custom_plot_window.deiconify()
            self.custom_plot_window.lift()
            return
        selected = tuple(
            tag
            for tag, visible in zip(
                tags,
                (
                    self.show_u_chart_var.get(),
                    self.show_balance_chart_var.get(),
                ),
            )
            if visible
        )
        self.custom_plot_options = replace(
            self.custom_plot_options,
            show_rolling_average=self.show_rolling_average_var.get(),
            rolling_average_samples=self._rolling_average_window() or 15,
            connect_discontinuities=self.connect_discontinuities_var.get(),
            legend=(
                self.custom_plot_options.legend
                if self.show_chart_legends_var.get()
                else "None"
            ),
        )
        excel_tags = self.custom_excel_tags or tags
        self.custom_plot_window = PlotDialog(
            self,
            rows=rows,
            tags=tags,
            selected_tags=selected,
            chart_mode=self.custom_plot_mode,
            on_selection_changed=self._set_custom_plot_tags,
            on_mode_changed=self._set_custom_plot_mode,
            python_options=self.custom_plot_options,
            excel_selected_tags=excel_tags,
            excel_options=self.custom_excel_options,
            on_python_options_changed=self._set_custom_plot_options,
            on_excel_selection_changed=self._set_custom_excel_tags,
            on_excel_options_changed=self._set_custom_excel_options,
            range_start=self.last_samples[0].timestamp,
            range_end=self.last_samples[-1].timestamp,
        )

    def _set_custom_plot_tags(
        self,
        tags: tuple[TagIdentity, ...],
    ) -> None:
        visible_maps = {tag.map_name for tag in tags}
        self.show_u_chart_var.set("U_VALUE" in visible_maps)
        self.show_balance_chart_var.set("DUTY_MISMATCH" in visible_maps)
        if not visible_maps:
            self.show_u_chart_var.set(True)
        self._apply_trend_visibility()
        self.canvas.draw_idle()

    def _set_custom_plot_mode(self, mode: str) -> None:
        self.custom_plot_mode = mode

    def _set_custom_plot_options(self, options: PythonPlotOptions) -> None:
        self.custom_plot_options = options
        self.show_rolling_average_var.set(options.show_rolling_average)
        self.rolling_average_samples_var.set(options.rolling_average_samples)
        self.connect_discontinuities_var.set(options.connect_discontinuities)
        self.show_chart_legends_var.set(options.legend != "None")
        self._trend_display_changed()

    def _set_custom_excel_tags(
        self,
        tags: tuple[TagIdentity, ...],
    ) -> None:
        self.custom_excel_tags = tags

    def _set_custom_excel_options(self, options: ExcelPlotOptions) -> None:
        self.custom_excel_options = options

    def _close_custom_plot(self) -> None:
        if self.custom_plot_window is None:
            return
        try:
            if self.custom_plot_window.winfo_exists():
                self.custom_plot_window.destroy()
        except tk.TclError:
            pass
        self.custom_plot_window = None

    def _export(self) -> None:
        if not self.last_samples or self.current is None:
            return
        destination = filedialog.asksaveasfilename(
            title="Export U-value results",
            defaultextension=".csv",
            filetypes=(("CSV files", "*.csv"),),
            initialfile=f"{self.current['id']}_u_value.csv",
            parent=self,
        )
        if not destination:
            return
        path = Path(destination)
        with path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                (
                    "timestamp",
                    "sample_interval_seconds",
                    "u_value",
                    "raw_u_value",
                    "lmtd_f",
                    "corrected_lmtd_f",
                    "lmtd_correction_factor",
                    "heat_duty_btu_hr",
                    "hot_duty_btu_hr",
                    "cold_duty_btu_hr",
                    "energy_balance_pct",
                    "hot_cp",
                    "cold_cp",
                    "glycerine_percent",
                )
            )
            for item in self.last_samples:
                writer.writerow(
                    (
                        item.timestamp.isoformat(sep=" "),
                        self.last_sample_seconds,
                        item.u_value,
                        item.raw_u_value,
                        item.lmtd,
                        item.corrected_lmtd,
                        item.lmtd_correction_factor,
                        item.heat_duty_btu_hr,
                        item.hot_duty_btu_hr,
                        item.cold_duty_btu_hr,
                        item.energy_balance_pct,
                        item.hot_cp,
                        item.cold_cp,
                        item.glycerine_percent,
                    )
                )
        self.status_var.set(
            f"Exported {len(self.last_samples):,} rows at "
            f"{trend_interval_label(self.last_sample_seconds)} intervals to {path}"
        )

    def destroy(self) -> None:
        if self._run_active:
            self._cancel_run()
        self._close_custom_plot()
        self._close_learning_plot()
        for sequence, binding_id in self._learning_wheel_bindings:
            try:
                self.unbind(sequence, binding_id)
            except tk.TclError:
                pass
        self._learning_wheel_bindings.clear()
        if self._readiness_after_id is not None:
            try:
                self.after_cancel(self._readiness_after_id)
            except tk.TclError:
                pass
            self._readiness_after_id = None
        if self._main_pane_resize_after_id is not None:
            try:
                self.after_cancel(self._main_pane_resize_after_id)
            except tk.TclError:
                pass
            self._main_pane_resize_after_id = None
        if self._prewarm_after_id is not None:
            try:
                self.after_cancel(self._prewarm_after_id)
            except tk.TclError:
                pass
            self._prewarm_after_id = None
        for canvas in (
            getattr(self, "canvas", None),
            getattr(self, "learning_history_canvas", None),
        ):
            idle_draw_id = getattr(canvas, "_idle_draw_id", None)
            if idle_draw_id is not None:
                try:
                    canvas.get_tk_widget().after_cancel(idle_draw_id)
                except tk.TclError:
                    pass
                canvas._idle_draw_id = None
        super().destroy()


def main() -> None:
    from lenz.synthetic_data import ensure_default_demo

    ensure_default_demo(SOURCES["live"])
    UValueApp().mainloop()


if __name__ == "__main__":
    main()
