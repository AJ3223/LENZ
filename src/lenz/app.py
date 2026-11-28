from __future__ import annotations

import threading
import traceback
from dataclasses import replace
from datetime import datetime, time, timedelta
import math
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Callable

try:
    from tkinterdnd2 import DND_TEXT, TkinterDnD

    APP_BASE = TkinterDnD.Tk
    DRAG_DROP_AVAILABLE = True
except ImportError:
    DND_TEXT = "DND_Text"
    APP_BASE = tk.Tk
    DRAG_DROP_AVAILABLE = False

from .config import (
    EXCEL_DATA_ROWS_PER_SHEET,
    FETCH_BATCH_SIZE,
    MAX_CHART_POINTS_PER_SERIES,
    MAX_CONDITIONS,
    MAX_EXCEL_EXPORT_ROWS,
    MAX_FORMULA_INPUT_VALUES,
    MAX_LIVE_QUERY_VALUES,
    MAX_SELECTED_TAGS,
    PREVIEW_ROW_LIMIT,
    SOURCES,
)
from .database import (
    ALLOWED_OPERATORS,
    OUTPUT_COLUMNS,
    HistorianRepository,
    LocalQueryTimeoutError,
    QueryCancelledError,
)
from .exporter import export_to_excel
from .formula_ui import FormulaDialog
from .formulas import (
    FormulaDefinition,
    PLOT_STYLE_LINE,
    SeriesStyle,
    calculate_formula_rows,
    normalize_plot_style,
    validate_formula_definitions,
)
from .imports import (
    UNKNOWN_UNIT_DISPLAY,
    ImportReview,
    ImportSelection,
    build_manual_import,
    load_transient_import,
    rebuild_transient_import,
    review_import,
    transient_import_entries,
)
from .models import (
    CONDITION_MATCH_ALL,
    CONDITION_MATCH_ANY,
    Condition,
    QueryRequest,
    QuerySummary,
    TagIdentity,
    TransientImport,
    normalize_condition_match_mode,
)
from .plotting import (
    CHART_MODE_SEPARATE,
    ExcelPlotOptions,
    PlotDialog,
    PythonPlotOptions,
    limit_plot_tags,
)
from .tag_input import resolve_tag_import
from .tag_analysis.analysis import (
    PreprocessCondition,
    downsample_rows,
    filter_rows_by_preprocess_conditions,
)
from .trend_controls import (
    DEFAULT_TREND_INTERVAL_SECONDS,
    build_trend_interval_selector,
    trend_interval_label,
    trend_interval_seconds,
)
from .ui_layout import (
    NO_SAVED_CONFIG_LABEL,
    ScrollablePage,
    apply_lenz_windows_identity,
    build_workspace_header,
    configure_lenz_theme,
    is_no_saved_config,
    saved_config_selector_values,
    set_preferred_window_size,
    style_lenz_listbox,
)
from .u_value.series import (
    configured_u_input_identities,
    configured_u_identities,
    read_configured_u_rows,
)
from .u_value.series_ui import ConfiguredUValueDialog
from .session_config import (
    SAVED_SESSION_DIR,
    SavedIdentityResolver,
    SessionConfig,
    list_session_configs,
    load_session_config,
    resolve_saved_identities,
    safe_session_filename,
    save_session_config,
)


CONDITION_MATCH_LABELS = {
    CONDITION_MATCH_ALL: "All (AND)",
    CONDITION_MATCH_ANY: "Any (OR)",
}
CONDITION_MATCH_MODES_BY_LABEL = {
    label: mode for mode, label in CONDITION_MATCH_LABELS.items()
}


def parse_datetime(value: str, *, end_of_day: bool = False) -> datetime:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Enter both a start and end date/time.")
    try:
        if len(cleaned) == 10:
            parsed_date = datetime.strptime(cleaned, "%Y-%m-%d").date()
            parsed = datetime.combine(
                parsed_date,
                time.max if end_of_day else time.min,
            )
        else:
            parsed = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"Invalid date/time {value!r}. Use YYYY-MM-DD or YYYY-MM-DD HH:MM[:SS]."
        ) from exc
    if parsed.utcoffset() is not None:
        raise ValueError(
            "Use plant-local date/time without a timezone offset."
        )
    return parsed


def _formula_preview_rows(
    repository: HistorianRepository,
    request: QueryRequest,
    definitions: tuple[FormulaDefinition, ...],
    additional_rows: tuple[tuple[object, ...], ...],
    *,
    source_result_rows: int,
) -> tuple[tuple[object, ...], ...]:
    """Calculate aligned formulas before applying the per-series chart cap."""
    if not definitions:
        return ()
    combined_input_rows = source_result_rows + len(additional_rows)
    if combined_input_rows > MAX_FORMULA_INPUT_VALUES:
        raise ValueError(
            f"Calculated chart values need {combined_input_rows:,} source values. "
            "Narrow the date range or tag selection to "
            f"{MAX_FORMULA_INPUT_VALUES:,} values or fewer."
        )
    source_rows: list[tuple[object, ...]] = []
    if request.selected_tags:
        with repository.stream(request) as cursor:
            while True:
                batch = cursor.fetchmany(FETCH_BATCH_SIZE)
                if not batch:
                    break
                source_rows.extend(tuple(row) for row in batch)
    calculated = calculate_formula_rows(
        definitions,
        (*source_rows, *additional_rows),
    )
    return downsample_rows(
        calculated,
        tuple(definition.identity for definition in definitions),
        maximum_points_per_series=MAX_CHART_POINTS_PER_SERIES,
    )


def _read_all_rows(
    repository: HistorianRepository,
    request: QueryRequest,
) -> tuple[tuple[object, ...], ...]:
    rows: list[tuple[object, ...]] = []
    with repository.stream(request) as cursor:
        while batch := cursor.fetchmany(FETCH_BATCH_SIZE):
            rows.extend(tuple(row) for row in batch)
            if len(rows) > MAX_FORMULA_INPUT_VALUES:
                raise ValueError(
                    "Pre-process filtering is limited to "
                    f"{MAX_FORMULA_INPUT_VALUES:,} source values. Narrow the "
                    "date range or selected values."
                )
    return tuple(rows)


def _matching_ranges_from_rows(
    rows: tuple[tuple[object, ...], ...],
    sample_seconds: int,
) -> tuple[tuple[datetime, datetime], ...]:
    timestamps = sorted(
        {
            row[0]
            for row in rows
            if row and isinstance(row[0], datetime)
        }
    )
    if not timestamps:
        return ()
    maximum_gap = timedelta(seconds=sample_seconds * 1.5)
    ranges: list[tuple[datetime, datetime]] = []
    run_start = timestamps[0]
    previous = timestamps[0]
    for timestamp in timestamps[1:]:
        if timestamp - previous > maximum_gap:
            ranges.append((run_start, previous))
            run_start = timestamp
        previous = timestamp
    ranges.append((run_start, previous))
    return tuple(ranges)


def recent_time_range(
    duration: timedelta,
    *,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    if duration <= timedelta(0):
        raise ValueError("The time range duration must be positive.")
    end = (now or datetime.now()).replace(second=0, microsecond=0)
    if end.utcoffset() is not None:
        end = end.replace(tzinfo=None)
    return end - duration, end


def load_source_data(
    repository: HistorianRepository,
) -> tuple[
    tuple[datetime | None, datetime | None, int],
    list[TagIdentity],
    str | None,
]:
    coverage = repository.coverage()
    tags = repository.list_tags()
    live_warning = None
    if repository.is_live:
        from .live_ip21 import LiveIP21Unavailable, ensure_live_connection

        try:
            ensure_live_connection(tags)
        except LiveIP21Unavailable as exc:
            live_warning = str(exc)
    return coverage, tags, live_warning


class ConditionDialog(tk.Toplevel):
    """Compatibility entry point for the shared U-value condition editor."""

    def __new__(cls, parent: tk.Misc, tags, *args, **kwargs):
        if cls is ConditionDialog:
            # Import lazily because the U-value module imports common helpers
            # from this module while LENZ starts.
            from .u_value.app import ConditionDialog as UValueConditionDialog

            return UValueConditionDialog(parent, tags, *args, **kwargs)
        return super().__new__(cls)

    def __init__(self, parent: tk.Misc, tags: list[TagIdentity]):
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Add condition")
        self.geometry("720x480")
        self.minsize(560, 380)
        self.transient(parent)
        self.grab_set()
        self.result: Condition | None = None
        self.tags = tags
        self.filtered_tags = list(tags)

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Condition tag").pack(anchor="w")
        self.search_var = tk.StringVar()
        search = ttk.Entry(body, textvariable=self.search_var)
        search.pack(fill="x", pady=(3, 6))
        search.focus_set()
        self.search_var.trace_add("write", lambda *_: self._refresh())

        list_frame = ttk.Frame(body)
        list_frame.pack(fill="both", expand=True)
        self.listbox = tk.Listbox(list_frame, exportselection=False)
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=scroll.set)
        self.listbox.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        controls = ttk.Frame(body)
        controls.pack(fill="x", pady=(10, 0))
        ttk.Label(controls, text="Operator").pack(side="left")
        self.operator_var = tk.StringVar(value=">")
        operators = ttk.Combobox(
            controls,
            textvariable=self.operator_var,
            values=(">", ">=", "<", "<=", "=", "!=", "<>"),
            state="readonly",
            width=5,
        )
        operators.pack(side="left", padx=(6, 16))
        ttk.Label(controls, text="Value").pack(side="left")
        self.value_var = tk.StringVar()
        ttk.Entry(controls, textvariable=self.value_var, width=18).pack(side="left", padx=6)
        ttk.Button(controls, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(
            controls,
            text="Add condition",
            command=self._accept,
            style="PL.Primary.TButton",
        ).pack(side="right", padx=6)

        self.listbox.bind("<Double-Button-1>", lambda _event: self._accept())
        self.bind("<Escape>", lambda _event: self.destroy())
        self._refresh()

    def _refresh(self) -> None:
        needle = self.search_var.get().strip().casefold()
        self.filtered_tags = [
            tag
            for tag in self.tags
            if not needle
            or needle in tag.tag.casefold()
            or needle in tag.description.casefold()
            or needle in tag.area.casefold()
        ]
        self.listbox.delete(0, "end")
        for tag in self.filtered_tags:
            description = f" — {tag.description[:75]}" if tag.description else ""
            self.listbox.insert("end", tag.display + description)
        if self.filtered_tags:
            self.listbox.selection_set(0)

    def _accept(self) -> None:
        selection = self.listbox.curselection()
        if not selection:
            messagebox.showwarning("Condition", "Select a condition tag.", parent=self)
            return
        try:
            value = float(self.value_var.get().replace(",", ""))
        except ValueError:
            messagebox.showwarning("Condition", "Enter a numeric condition value.", parent=self)
            return
        if not math.isfinite(value):
            messagebox.showwarning(
                "Condition",
                "Enter a finite numeric condition value.",
                parent=self,
            )
            return
        operator = self.operator_var.get()
        if operator not in ALLOWED_OPERATORS:
            messagebox.showwarning("Condition", "Select a supported operator.", parent=self)
            return
        self.result = Condition(self.filtered_tags[selection[0]], operator, value)
        self.destroy()


class ImportReviewDialog(tk.Toplevel):
    KIND_LABELS = {
        "Lab / quality": "quality",
        "Maintenance / event": "maintenance",
        "Other data": "data",
    }

    def __init__(
        self,
        parent: tk.Misc,
        path: Path,
        review: ImportReview,
    ) -> None:
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title(f"Review data import \u2014 {path.name}")
        self.geometry("1220x720")
        self.minsize(900, 560)
        self.transient(parent)
        self.grab_set()
        self.path = path
        self.review = review
        self.result: ImportSelection | None = None
        self.field_settings: dict[str, dict[str, object]] = {}
        self._active_source: str | None = None
        self._tree_sources: dict[str, str] = {}
        self._load_review_defaults(review)

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=1)
        ttk.Label(
            body,
            text=(
                f"Choose exactly which fields from {path.name} enter this study. "
                "LENZ reads the source file only; the workbook is never changed."
            ),
            wraplength=1160,
        ).grid(row=0, column=0, sticky="w", pady=(0, 8))

        choices = ttk.Frame(body)
        choices.grid(row=1, column=0, sticky="ew")
        choices.columnconfigure(1, weight=1)
        choices.columnconfigure(3, weight=2)
        ttk.Label(choices, text="Dataset type").grid(row=0, column=0, sticky="w")
        kind_label = next(
            label
            for label, kind in self.KIND_LABELS.items()
            if kind == review.kind
        )
        self.kind_var = tk.StringVar(value=kind_label)
        self.kind_combo = ttk.Combobox(
            choices,
            textvariable=self.kind_var,
            values=tuple(self.KIND_LABELS),
            state="readonly",
            width=24,
        )
        self.kind_combo.grid(row=0, column=1, sticky="ew", padx=(8, 18))
        ttk.Label(choices, text="Timestamp column").grid(
            row=0, column=2, sticky="w"
        )
        self.timestamp_var = tk.StringVar(value=review.timestamp_column)
        self.timestamp_combo = ttk.Combobox(
            choices,
            textvariable=self.timestamp_var,
            values=review.headers,
            state="readonly",
        )
        self.timestamp_combo.grid(row=0, column=3, sticky="ew", padx=(8, 0))
        self.kind_combo.bind("<<ComboboxSelected>>", self._dataset_type_changed)
        self.timestamp_combo.bind(
            "<<ComboboxSelected>>",
            self._timestamp_changed,
        )

        toolbar = ttk.Frame(body)
        toolbar.grid(row=2, column=0, sticky="ew", pady=(10, 6))
        toolbar.columnconfigure(1, weight=1)
        ttk.Label(toolbar, text="Search fields").grid(row=0, column=0, sticky="w")
        self.search_var = tk.StringVar()
        search = ttk.Entry(toolbar, textvariable=self.search_var)
        search.grid(row=0, column=1, sticky="ew", padx=(8, 12))
        self.search_var.trace_add("write", lambda *_args: self._refresh_tree())
        ttk.Button(
            toolbar,
            text="Select populated",
            command=self._select_populated,
        ).grid(row=0, column=2)
        ttk.Button(toolbar, text="Clear", command=self._clear_fields).grid(
            row=0, column=3, padx=(6, 0)
        )

        table = ttk.Frame(body)
        table.grid(row=3, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.field_tree = ttk.Treeview(
            table,
            columns=(
                "include",
                "source",
                "display",
                "unit",
                "type",
                "populated",
                "samples",
            ),
            show="headings",
            selectmode="browse",
        )
        for column, label, width, anchor in (
            ("include", "Include", 68, "center"),
            ("source", "Source column", 190, "w"),
            ("display", "Display name", 190, "w"),
            ("unit", "Unit", 110, "w"),
            ("type", "Detected type", 100, "w"),
            ("populated", "Populated", 85, "e"),
            ("samples", "Sample values", 360, "w"),
        ):
            self.field_tree.heading(column, text=label)
            self.field_tree.column(
                column,
                width=width,
                minwidth=55,
                anchor=anchor,
                stretch=column in {"source", "display", "samples"},
            )
        self.field_tree.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(
            table,
            orient="vertical",
            command=self.field_tree.yview,
        )
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(
            table,
            orient="horizontal",
            command=self.field_tree.xview,
        )
        horizontal.grid(row=1, column=0, sticky="ew")
        self.field_tree.configure(
            yscrollcommand=vertical.set,
            xscrollcommand=horizontal.set,
        )
        self.field_tree.bind("<<TreeviewSelect>>", self._field_selected)
        self.field_tree.bind("<Button-1>", self._tree_clicked, add=True)
        self.field_tree.bind("<space>", self._toggle_selected_field)

        editor = ttk.LabelFrame(
            body,
            text="Selected field label",
            padding=8,
        )
        editor.grid(row=4, column=0, sticky="ew", pady=(8, 0))
        editor.columnconfigure(1, weight=2)
        editor.columnconfigure(3, weight=1)
        ttk.Label(editor, text="Display name").grid(row=0, column=0, sticky="w")
        self.alias_var = tk.StringVar()
        ttk.Entry(editor, textvariable=self.alias_var).grid(
            row=0, column=1, sticky="ew", padx=(8, 16)
        )
        ttk.Label(editor, text="Unit").grid(row=0, column=2, sticky="w")
        self.unit_var = tk.StringVar()
        ttk.Entry(editor, textvariable=self.unit_var).grid(
            row=0, column=3, sticky="ew", padx=(8, 8)
        )
        ttk.Button(
            editor,
            text="Update field",
            command=self._apply_field_edits,
        ).grid(row=0, column=4)

        self.summary_var = tk.StringVar()
        ttk.Label(
            body,
            textvariable=self.summary_var,
            wraplength=1160,
        ).grid(row=5, column=0, sticky="w", pady=(8, 0))
        buttons = ttk.Frame(body)
        buttons.grid(row=6, column=0, sticky="ew", pady=(12, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(
            buttons,
            text="Import selected fields",
            command=self._accept,
            style="PL.Primary.TButton",
        ).pack(side="right", padx=(0, 7))
        self.bind("<Escape>", lambda _event: self.destroy())
        self._refresh_tree()
        self._refresh_summary()

    def _load_review_defaults(self, review: ImportReview) -> None:
        existing = self.field_settings
        self.field_settings = {}
        for field in review.fields:
            prior = existing.get(field.source_column)
            self.field_settings[field.source_column] = {
                "include": (
                    prior["include"] if prior is not None else field.default_include
                ),
                "alias": (
                    prior["alias"] if prior is not None else field.display_name
                ),
                "unit": (
                    prior["unit"]
                    if prior is not None
                    else field.unit or UNKNOWN_UNIT_DISPLAY
                ),
            }

    def _reload_review(
        self,
        *,
        kind: str,
        timestamp_column: str | None,
    ) -> None:
        old_review = self.review
        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            updated = review_import(
                self.path,
                kind,
                timestamp_column=timestamp_column,
            )
        except Exception as exc:
            messagebox.showerror("Review data import", str(exc), parent=self)
            self.kind_var.set(
                next(
                    label
                    for label, value in self.KIND_LABELS.items()
                    if value == old_review.kind
                )
            )
            self.timestamp_var.set(old_review.timestamp_column)
            return
        finally:
            self.configure(cursor="")
        self.review = updated
        self.timestamp_combo.configure(values=updated.headers)
        self.timestamp_var.set(updated.timestamp_column)
        self._active_source = None
        self.alias_var.set("")
        self.unit_var.set("")
        self._load_review_defaults(updated)
        self._refresh_tree()
        self._refresh_summary()

    def _dataset_type_changed(self, _event=None) -> None:
        kind = self.KIND_LABELS[self.kind_var.get()]
        self._reload_review(kind=kind, timestamp_column=None)

    def _timestamp_changed(self, _event=None) -> None:
        self._commit_active_editor()
        self._reload_review(
            kind=self.review.kind,
            timestamp_column=self.timestamp_var.get(),
        )

    def _field_by_source(self, source: str):
        return next(
            field for field in self.review.fields if field.source_column == source
        )

    def _refresh_tree(self) -> None:
        if not hasattr(self, "field_tree"):
            return
        selected_source = self._active_source
        self.field_tree.delete(*self.field_tree.get_children())
        self._tree_sources = {}
        search = self.search_var.get().strip().casefold()
        for index, field in enumerate(self.review.fields):
            settings = self.field_settings[field.source_column]
            haystack = " ".join(
                (
                    field.source_column,
                    str(settings["alias"]),
                    str(settings["unit"]),
                    " ".join(field.sample_values),
                )
            ).casefold()
            if search and search not in haystack:
                continue
            iid = str(index)
            self._tree_sources[iid] = field.source_column
            notes = []
            if field.identifier_like:
                notes.append("identifier")
            if field.constant:
                notes.append("constant")
            detected = field.detected_type
            if notes:
                detected += "; " + ", ".join(notes)
            self.field_tree.insert(
                "",
                "end",
                iid=iid,
                values=(
                    "\u2713" if settings["include"] else "",
                    field.source_column,
                    settings["alias"],
                    settings["unit"],
                    detected,
                    f"{field.populated_count:,}",
                    " | ".join(field.sample_values),
                ),
            )
            if field.source_column == selected_source:
                self.field_tree.selection_set(iid)

    def _refresh_summary(self) -> None:
        review = self.review
        default_off = sum(
            field.populated_count > 0
            and (field.identifier_like or field.constant)
            for field in review.fields
        )
        summary = (
            f"{review.source_rows:,} source rows; "
            f"{review.usable_source_rows:,} usable dates; "
            f"{review.skipped_date_rows:,} skipped blank/invalid dates; "
            f"{review.duplicate_rows:,} duplicate rows; "
            f"{review.duplicate_timestamp_rows:,} repeated timestamps."
        )
        if default_off:
            summary += (
                f" {default_off:,} populated identifier/constant field(s) "
                "were left off by default and remain selectable."
            )
        self.summary_var.set(summary)

    def _field_selected(self, _event=None) -> None:
        selection = self.field_tree.selection()
        if not selection:
            return
        source = self._tree_sources.get(selection[0])
        if source is None or source == self._active_source:
            return
        self._commit_active_editor()
        self._active_source = source
        settings = self.field_settings[source]
        self.alias_var.set(str(settings["alias"]))
        self.unit_var.set(str(settings["unit"]))

    def _commit_active_editor(self) -> bool:
        if self._active_source is None:
            return True
        alias = self.alias_var.get().strip()
        if not alias:
            return False
        self.field_settings[self._active_source]["alias"] = alias
        self.field_settings[self._active_source]["unit"] = (
            self.unit_var.get().strip() or UNKNOWN_UNIT_DISPLAY
        )
        return True

    def _apply_field_edits(self) -> None:
        if self._active_source is None:
            messagebox.showwarning(
                "Review data import",
                "Choose a field to edit first.",
                parent=self,
            )
            return
        if not self._commit_active_editor():
            messagebox.showwarning(
                "Review data import",
                "Enter a display name for the selected field.",
                parent=self,
            )
            return
        self._refresh_tree()

    def _tree_clicked(self, event) -> None:
        row = self.field_tree.identify_row(event.y)
        column = self.field_tree.identify_column(event.x)
        if row and column == "#1":
            source = self._tree_sources[row]
            self._toggle_source(source)

    def _toggle_selected_field(self, _event=None) -> str:
        selection = self.field_tree.selection()
        if selection:
            self._toggle_source(self._tree_sources[selection[0]])
        return "break"

    def _toggle_source(self, source: str) -> None:
        field = self._field_by_source(source)
        if field.populated_count == 0:
            return
        settings = self.field_settings[source]
        settings["include"] = not bool(settings["include"])
        self._refresh_tree()

    def _select_populated(self) -> None:
        for field in self.review.fields:
            self.field_settings[field.source_column]["include"] = (
                field.populated_count > 0
            )
        self._refresh_tree()

    def _clear_fields(self) -> None:
        for settings in self.field_settings.values():
            settings["include"] = False
        self._refresh_tree()

    def _accept(self) -> None:
        if not self._commit_active_editor():
            messagebox.showwarning(
                "Review data import",
                "Every selected field needs a display name.",
                parent=self,
            )
            return
        included = tuple(
            field.source_column
            for field in self.review.fields
            if field.populated_count > 0
            and bool(self.field_settings[field.source_column]["include"])
        )
        if not included:
            messagebox.showwarning(
                "Review data import",
                "Choose at least one populated field to import.",
                parent=self,
            )
            return
        aliases = {
            source: str(self.field_settings[source]["alias"]).strip()
            for source in included
        }
        if len({value.casefold() for value in aliases.values()}) != len(aliases):
            messagebox.showwarning(
                "Review data import",
                "Selected field display names must be unique.",
                parent=self,
            )
            return
        units = {
            source: str(self.field_settings[source]["unit"]).strip()
            for source in included
        }
        self.result = ImportSelection(
            kind=self.review.kind,
            timestamp_column=self.review.timestamp_column,
            included_columns=included,
            aliases=aliases,
            units=units,
        )
        self.destroy()


class DateTimeDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Misc,
        *,
        title: str,
        value: str,
    ):
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title(title)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: str | None = None
        try:
            initial = parse_datetime(value)
        except ValueError:
            initial = datetime.now().replace(second=0, microsecond=0)

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text="Use the arrows or type only the part you want to change.",
            style="Sub.TLabel",
        ).grid(row=0, column=0, columnspan=6, sticky="w", pady=(0, 9))

        values = (
            ("Year", initial.year, 2000, 2100, 6),
            ("Month", initial.month, 1, 12, 5),
            ("Day", initial.day, 1, 31, 5),
            ("Hour", initial.hour, 0, 23, 5),
            ("Minute", initial.minute, 0, 59, 5),
            ("Second", initial.second, 0, 59, 5),
        )
        self.parts: dict[str, tk.IntVar] = {}
        for column, (label, current, minimum, maximum, width) in enumerate(values):
            ttk.Label(body, text=label).grid(
                row=1,
                column=column,
                sticky="w",
                padx=(0, 6),
            )
            variable = tk.IntVar(value=current)
            self.parts[label.casefold()] = variable
            ttk.Spinbox(
                body,
                from_=minimum,
                to=maximum,
                width=width,
                textvariable=variable,
                wrap=True,
            ).grid(row=2, column=column, sticky="ew", padx=(0, 6))

        shortcuts = ttk.Frame(body)
        shortcuts.grid(
            row=3,
            column=0,
            columnspan=6,
            sticky="ew",
            pady=(10, 0),
        )
        ttk.Button(shortcuts, text="Now", command=self._use_now).pack(side="left")
        ttk.Button(
            shortcuts,
            text="Start of day",
            command=lambda: self._set_clock(0, 0, 0),
        ).pack(side="left", padx=(6, 0))
        ttk.Button(
            shortcuts,
            text="End of day",
            command=lambda: self._set_clock(23, 59, 59),
        ).pack(side="left", padx=(6, 0))
        ttk.Button(shortcuts, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(
            shortcuts,
            text="Apply",
            command=self._accept,
            style="PL.Primary.TButton",
        ).pack(
            side="right",
            padx=(0, 6),
        )
        self.bind("<Return>", lambda _event: self._accept())
        self.bind("<Escape>", lambda _event: self.destroy())

    def _set_datetime(self, value: datetime) -> None:
        for name, part in (
            ("year", value.year),
            ("month", value.month),
            ("day", value.day),
            ("hour", value.hour),
            ("minute", value.minute),
            ("second", value.second),
        ):
            self.parts[name].set(part)

    def _use_now(self) -> None:
        self._set_datetime(datetime.now().replace(microsecond=0))

    def _set_clock(self, hour: int, minute: int, second: int) -> None:
        self.parts["hour"].set(hour)
        self.parts["minute"].set(minute)
        self.parts["second"].set(second)

    def _accept(self) -> None:
        try:
            value = datetime(
                self.parts["year"].get(),
                self.parts["month"].get(),
                self.parts["day"].get(),
                self.parts["hour"].get(),
                self.parts["minute"].get(),
                self.parts["second"].get(),
            )
        except (tk.TclError, ValueError) as exc:
            messagebox.showwarning("Date and time", str(exc), parent=self)
            return
        self.result = value.strftime("%Y-%m-%d %H:%M:%S")
        self.destroy()


class ManualDataDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Misc,
        item: TransientImport | None = None,
    ):
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Edit imported data" if item else "Add manual data")
        self.geometry("800x520")
        self.minsize(560, 400)
        self.transient(parent)
        self.grab_set()
        self.item = item
        self.result: TransientImport | None = None
        self.entries = transient_import_entries(item) if item else []
        self._editing_index: int | None = None

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text=(
                "Edit, add, or remove individual date/header/value rows. Reuse a "
                "header at different dates, or use different headers in one dataset."
                if item
                else
                "Add one row for each value. Reuse a header at different dates, "
                "or enter different headers and dates in the same manual dataset."
            ),
            style="Sub.TLabel",
            wraplength=790,
        ).pack(fill="x")

        name_frame = ttk.Frame(body)
        name_frame.pack(fill="x", pady=(10, 0))
        ttk.Label(name_frame, text="Dataset name").pack(side="left")
        self.name_var = tk.StringVar(value=item.name if item else "")
        ttk.Entry(name_frame, textvariable=self.name_var).pack(
            side="left",
            fill="x",
            expand=True,
            padx=(8, 0),
        )

        entry_frame = ttk.LabelFrame(body, text="New value", padding=9)
        entry_frame.pack(fill="x", pady=(8, 8))
        entry_frame.columnconfigure(0, weight=2)
        entry_frame.columnconfigure(1, weight=2)
        entry_frame.columnconfigure(2, weight=2)
        for column, label in enumerate(("Date and time", "Header", "Value")):
            ttk.Label(entry_frame, text=label).grid(
                row=0, column=column, sticky="w", padx=(0, 7)
            )
        self.date_var = tk.StringVar(
            value=datetime.now().replace(second=0, microsecond=0).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        )
        self.header_var = tk.StringVar()
        self.value_var = tk.StringVar()
        self.date_entry = ttk.Entry(entry_frame, textvariable=self.date_var)
        self.header_entry = ttk.Entry(entry_frame, textvariable=self.header_var)
        self.value_entry = ttk.Entry(entry_frame, textvariable=self.value_var)
        self.date_entry.grid(row=1, column=0, sticky="ew", padx=(0, 7), pady=(3, 0))
        self.header_entry.grid(row=1, column=1, sticky="ew", padx=(0, 7), pady=(3, 0))
        self.value_entry.grid(row=1, column=2, sticky="ew", padx=(0, 7), pady=(3, 0))
        self.add_row_button = ttk.Button(
            entry_frame,
            text="Add row",
            command=self._add_row,
        )
        self.add_row_button.grid(
            row=1, column=3, sticky="ew", pady=(3, 0)
        )

        table_frame = ttk.Frame(body)
        table_frame.pack(fill="both", expand=True)
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(
            table_frame,
            columns=("date", "header", "value"),
            show="headings",
            selectmode="extended",
        )
        for column, label, width in (
            ("date", "Date and time", 210),
            ("header", "Header", 250),
            ("value", "Value", 250),
        ):
            self.tree.heading(column, text=label)
            self.tree.column(column, width=width, anchor="w")
        vertical_scroll = ttk.Scrollbar(
            table_frame,
            orient="vertical",
            command=self.tree.yview,
        )
        horizontal_scroll = ttk.Scrollbar(
            table_frame,
            orient="horizontal",
            command=self.tree.xview,
        )
        self.tree.configure(
            yscrollcommand=vertical_scroll.set,
            xscrollcommand=horizontal_scroll.set,
        )
        self.tree.grid(row=0, column=0, sticky="nsew")
        vertical_scroll.grid(row=0, column=1, sticky="ns")
        horizontal_scroll.grid(row=1, column=0, sticky="ew")

        buttons = ttk.Frame(body)
        buttons.pack(fill="x", pady=(9, 0))
        ttk.Button(
            buttons,
            text="Edit selected row",
            command=self._begin_edit,
        ).pack(side="left")
        ttk.Button(
            buttons,
            text="Remove selected row",
            command=self._remove_rows,
            style="PL.Danger.TButton",
        ).pack(side="left", padx=(7, 0))
        self.clear_all_rows_button = ttk.Button(
            buttons,
            text="Clear all rows",
            command=self._clear_rows,
            style="PL.Danger.TButton",
        )
        self.clear_all_rows_button.pack(side="left", padx=(7, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(
            buttons,
            text="Save dataset" if item else "Add manual dataset",
            command=self._accept,
            style="PL.Primary.TButton",
        ).pack(side="right", padx=(0, 7))

        self.bind("<Escape>", lambda _event: self.destroy())
        self.bind("<Control-Return>", lambda _event: self._add_row())
        self.tree.bind("<Double-Button-1>", lambda _event: self._begin_edit())
        self._refresh_tree()
        self.header_entry.focus_set()

    def _add_row(self) -> bool:
        entry = (
            self.date_var.get().strip(),
            self.header_var.get().strip(),
            self.value_var.get().strip(),
        )
        try:
            build_manual_import([entry], name="Manual validation")
        except ValueError as exc:
            messagebox.showwarning("Manual data", str(exc), parent=self)
            return False
        if self._editing_index is None:
            self.entries.append(entry)
        else:
            self.entries[self._editing_index] = entry
            self._editing_index = None
            self.add_row_button.configure(text="Add row")
        self._refresh_tree()
        self.header_var.set("")
        self.value_var.set("")
        self.header_entry.focus_set()
        return True

    def _refresh_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for entry in self.entries:
            self.tree.insert("", "end", values=entry)

    def _begin_edit(self) -> None:
        selected = self.tree.selection()
        if len(selected) != 1:
            messagebox.showwarning(
                "Edit data",
                "Select one row to edit.",
                parent=self,
            )
            return
        index = self.tree.index(selected[0])
        date, header, value = self.entries[index]
        self._editing_index = index
        self.date_var.set(date)
        self.header_var.set(header)
        self.value_var.set(value)
        self.add_row_button.configure(text="Save row")
        self.header_entry.focus_set()

    def _remove_rows(self) -> None:
        selected = set(self.tree.selection())
        if not selected:
            messagebox.showwarning(
                "Manual data",
                "Select at least one manual row to remove.",
                parent=self,
            )
            return
        indexes = sorted(
            (self.tree.index(item_id) for item_id in selected),
            reverse=True,
        )
        for index in indexes:
            self.entries.pop(index)
        self._editing_index = None
        self.add_row_button.configure(text="Add row")
        self._refresh_tree()

    def _clear_rows(self) -> None:
        self.entries.clear()
        self._editing_index = None
        self.header_var.set("")
        self.value_var.set("")
        self.add_row_button.configure(text="Add row")
        self._refresh_tree()
        self.header_entry.focus_set()

    def _accept(self) -> None:
        if any(
            value.strip()
            for value in (
                self.header_var.get(),
                self.value_var.get(),
            )
        ) and not self._add_row():
            return
        try:
            if self.item is None:
                self.result = build_manual_import(
                    self.entries,
                    name=self.name_var.get(),
                )
            else:
                self.result = rebuild_transient_import(
                    self.item,
                    self.entries,
                    name=self.name_var.get(),
                )
        except ValueError as exc:
            messagebox.showwarning("Manual data", str(exc), parent=self)
            return
        self.destroy()


class EventInputDialog(tk.Toplevel):
    """Create one timestamped event as an ordinary imported text value."""

    def __init__(self, parent: tk.Misc):
        super().__init__(parent)
        configure_lenz_theme(self)
        self.title("Add event")
        self.geometry("560x250")
        self.resizable(True, False)
        self.transient(parent)
        self.grab_set()
        self.result: TransientImport | None = None

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        ttk.Label(body, text="Event label").grid(row=0, column=0, sticky="w")
        self.label_var = tk.StringVar(value="Event")
        self.label_entry = ttk.Entry(body, textvariable=self.label_var)
        self.label_entry.grid(row=0, column=1, sticky="ew", padx=(10, 0))

        ttk.Label(body, text="Date and time").grid(
            row=1,
            column=0,
            sticky="w",
            pady=(10, 0),
        )
        self.time_var = tk.StringVar(
            value=datetime.now().replace(second=0, microsecond=0).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        )
        time_controls = ttk.Frame(body)
        time_controls.grid(row=1, column=1, sticky="ew", padx=(10, 0), pady=(10, 0))
        time_controls.columnconfigure(0, weight=1)
        ttk.Entry(time_controls, textvariable=self.time_var).grid(
            row=0,
            column=0,
            sticky="ew",
        )
        ttk.Button(
            time_controls,
            text="Pick...",
            command=self._pick_time,
        ).grid(row=0, column=1, padx=(6, 0))

        ttk.Label(body, text="Details").grid(
            row=2,
            column=0,
            sticky="w",
            pady=(10, 0),
        )
        self.details_var = tk.StringVar(value="Event")
        ttk.Entry(body, textvariable=self.details_var).grid(
            row=2,
            column=1,
            sticky="ew",
            padx=(10, 0),
            pady=(10, 0),
        )
        ttk.Label(
            body,
            text=(
                "The event is stored with imported data, drawn as a timestamp "
                "marker, saved with Explore configurations, and included in export."
            ),
            style="Sub.TLabel",
            wraplength=520,
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(12, 0))

        buttons = ttk.Frame(body)
        buttons.grid(row=4, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(buttons, text="Cancel", command=self.destroy).pack(side="left")
        ttk.Button(
            buttons,
            text="Add event",
            command=self._accept,
            style="PL.Primary.TButton",
        ).pack(side="left", padx=(7, 0))
        self.bind("<Escape>", lambda _event: self.destroy())
        self.bind("<Return>", lambda _event: self._accept())
        self.label_entry.focus_set()

    def _pick_time(self) -> None:
        try:
            initial = parse_datetime(self.time_var.get())
        except ValueError:
            initial = datetime.now().replace(microsecond=0)
        dialog = DateTimeDialog(self, "Choose event date and time", initial)
        self.wait_window(dialog)
        if dialog.result:
            self.time_var.set(dialog.result)

    def _accept(self) -> None:
        label = self.label_var.get().strip()
        details = self.details_var.get().strip()
        if not label:
            messagebox.showwarning("Add event", "Enter an event label.", parent=self)
            return
        if not details:
            details = "Event"
        try:
            manual = build_manual_import(
                ((self.time_var.get(), label, details),),
                name=f"Event - {label}",
            )
            event_identity = replace(
                manual.tags[0],
                tag=f"Event: {label}",
                server="Event",
                description="Timestamped Explore event marker.",
                source_kind="event",
                numeric=False,
            )
            self.result = replace(
                manual,
                kind="event",
                tags=(event_identity,),
                rows=(replace(manual.rows[0], identity=event_identity),),
            )
        except ValueError as exc:
            messagebox.showwarning("Add event", str(exc), parent=self)
            return
        self.destroy()


class SavedConfigurationsDialog(tk.Toplevel):
    def __init__(self, parent: LENZApp):
        super().__init__(parent)
        configure_lenz_theme(self)
        self.parent_app = parent
        self.title("Saved configurations")
        self.geometry("1120x520")
        self.minsize(820, 360)
        self.transient(parent)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", self._close)
        self._labels_by_item: dict[str, str] = {}

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        ttk.Label(
            body,
            text="View, load, or delete any Explore configuration saved on this computer.",
        ).pack(anchor="w")
        self.summary_var = tk.StringVar()
        ttk.Label(
            body,
            textvariable=self.summary_var,
            style="Sub.TLabel",
        ).pack(anchor="w", pady=(2, 9))

        tree_frame = ttk.Frame(body)
        tree_frame.pack(fill="both", expand=True)
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        columns = (
            "name",
            "source",
            "time_range",
            "tags",
            "imports",
            "conditions",
            "formulas",
            "u_values",
        )
        self.tree = ttk.Treeview(
            tree_frame,
            columns=columns,
            show="headings",
            selectmode="browse",
        )
        headings = {
            "name": "Configuration",
            "source": "Source",
            "time_range": "Saved time range",
            "tags": "Tags",
            "imports": "Data sets",
            "conditions": "Conditions",
            "formulas": "Calculated",
            "u_values": "U values",
        }
        widths = {
            "name": 245,
            "source": 145,
            "time_range": 270,
            "tags": 55,
            "imports": 70,
            "conditions": 75,
            "formulas": 75,
            "u_values": 65,
        }
        for column in columns:
            self.tree.heading(column, text=headings[column])
            self.tree.column(
                column,
                width=widths[column],
                minwidth=45,
                anchor="w" if column in {"name", "source", "time_range"} else "center",
                stretch=column in {"name", "time_range"},
            )
        vertical = ttk.Scrollbar(
            tree_frame,
            orient="vertical",
            command=self.tree.yview,
        )
        horizontal = ttk.Scrollbar(
            tree_frame,
            orient="horizontal",
            command=self.tree.xview,
        )
        self.tree.configure(
            yscrollcommand=vertical.set,
            xscrollcommand=horizontal.set,
        )
        self.tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")

        actions = ttk.Frame(body)
        actions.pack(fill="x", pady=(10, 0))
        self.delete_button = ttk.Button(
            actions,
            text="Delete selected",
            command=self._delete_selected,
            style="PL.Danger.TButton",
            state="disabled",
        )
        self.delete_button.pack(side="left")
        ttk.Button(actions, text="Close", command=self._close).pack(side="right")
        self.load_button = ttk.Button(
            actions,
            text="Load selected",
            command=self._load_selected,
            style="PL.Primary.TButton",
            state="disabled",
        )
        self.load_button.pack(side="right", padx=(0, 6))

        self.tree.bind("<<TreeviewSelect>>", self._selection_changed)
        self.tree.bind("<Double-Button-1>", lambda _event: self._load_selected())
        self.bind("<Return>", lambda _event: self._load_selected())
        self.bind("<Escape>", lambda _event: self._close())
        self._refresh()

    def _refresh(self, selected_label: str | None = None) -> None:
        self.tree.delete(*self.tree.get_children())
        self._labels_by_item.clear()
        paths = self.parent_app.saved_config_paths
        self.summary_var.set(
            f"{len(paths):,} saved configuration"
            f"{'s' if len(paths) != 1 else ''}"
        )
        target_label = selected_label or self.parent_app.saved_config_var.get()
        target_item: str | None = None
        for label, path in paths.items():
            try:
                session = load_session_config(path)
                values = (
                    label,
                    session.source_label or "—",
                    f"{session.start_text}  →  {session.end_text}",
                    len(session.selected_tags),
                    len(session.imports),
                    len(session.conditions) + len(session.preprocess_conditions),
                    len(session.formulas),
                    len(session.u_value_equipment_ids),
                )
            except (OSError, TypeError, ValueError) as exc:
                values = (
                    label,
                    "Could not read",
                    str(exc),
                    "—",
                    "—",
                    "—",
                    "—",
                    "—",
                )
            item = self.tree.insert("", "end", values=values)
            self._labels_by_item[item] = label
            if label == target_label:
                target_item = item
        if target_item is None:
            children = self.tree.get_children()
            target_item = children[0] if children else None
        if target_item is not None:
            self.tree.selection_set(target_item)
            self.tree.focus(target_item)
            self.tree.see(target_item)
        self._selection_changed()

    def _selected_label(self) -> str | None:
        selection = self.tree.selection()
        if not selection:
            return None
        return self._labels_by_item.get(selection[0])

    def _selection_changed(self, _event: tk.Event | None = None) -> None:
        state = "normal" if self._selected_label() is not None else "disabled"
        self.load_button.configure(state=state)
        self.delete_button.configure(state=state)

    def _select_in_parent(self, label: str) -> None:
        self.parent_app.saved_config_var.set(label)
        self.parent_app._saved_config_selection_changed()

    def _load_selected(self) -> None:
        label = self._selected_label()
        if label is None:
            return
        self._select_in_parent(label)
        if self.parent_app._load_saved_config():
            self._close()

    def _delete_selected(self) -> None:
        label = self._selected_label()
        if label is None:
            return
        self._select_in_parent(label)
        if self.parent_app._delete_saved_config(parent=self):
            self._refresh()

    def _close(self) -> None:
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.parent_app.saved_config_manager = None
        self.destroy()


class LENZApp(APP_BASE):
    def __init__(self, *, initial_view: str = "explore"):
        apply_lenz_windows_identity()
        super().__init__()
        self.title("LENZ — Explore")
        set_preferred_window_size(self, 1260, 920)
        self.minsize(600, 420)

        self.source_by_label = {source.label: source for source in SOURCES.values()}
        self.repository = HistorianRepository(SOURCES["live"])
        self.live_tags: list[TagIdentity] = []
        self.tags: list[TagIdentity] = []
        self.filtered_tags: list[TagIdentity] = []
        self.selected_tags: list[TagIdentity] = []
        self.conditions: list[Condition] = []
        self.preprocess_conditions: list[PreprocessCondition] = []
        self.imports: list[TransientImport] = []
        self.u_value_equipment_ids: list[str] = []
        self.formulas: list[FormulaDefinition] = []
        self.series_styles: dict[tuple[str, str, str], str] = {}
        self.u_value_rows: tuple[tuple[object, ...], ...] = ()
        self.calculated_rows: tuple[tuple[object, ...], ...] = ()
        self.last_request: QueryRequest | None = None
        self.last_summary: QuerySummary | None = None
        self.live_read_warning: str | None = None
        self.preview_rows: tuple[tuple[object, ...], ...] = ()
        self.preprocessed_rows: tuple[tuple[object, ...], ...] = ()
        self.chart_rows: tuple[tuple[object, ...], ...] = ()
        self.condition_matching_ranges: tuple[tuple[datetime, datetime], ...] = ()
        self.plot_tags: tuple[TagIdentity, ...] = ()
        self.plot_chart_mode = CHART_MODE_SEPARATE
        self.plot_options = PythonPlotOptions()
        self.excel_plot_tags: tuple[TagIdentity, ...] = ()
        self.excel_plot_options = ExcelPlotOptions()
        self.plot_window: PlotDialog | None = None
        self._open_plot_after_id: str | None = None
        self._filter_after_id: str | None = None
        self._busy = False
        self._operation_cancelable = False
        self._cancel_requested = False
        self.saved_config_paths: dict[str, Path] = {}
        self.saved_config_manager: SavedConfigurationsDialog | None = None
        self.active_config_path: Path | None = None
        self._pending_session: SessionConfig | None = None
        self._pending_session_path: Path | None = None
        self._time_range_history: list[tuple[str, str]] = []
        self.trend_interval_var = tk.StringVar(
            value=trend_interval_label(DEFAULT_TREND_INTERVAL_SECONDS)
        )
        self.condition_match_mode_var = tk.StringVar(
            value=CONDITION_MATCH_LABELS[CONDITION_MATCH_ALL]
        )

        self._configure_styles()
        self._build_ui()
        self._refresh_saved_configs()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._load_source)

    def _configure_styles(self) -> None:
        configure_lenz_theme(self)

    def _build_ui(self) -> None:
        self.page = ScrollablePage(
            self,
            padding=14,
            minimum_content_width=920,
        )
        self.page.pack(fill="both", expand=True)
        root = self.page.content

        source_name = (
            "live IP.21"
            if self.repository.is_live
            else self.repository.source.label
        )
        header, _action = build_workspace_header(
            root,
            title="Explore",
            subtitle=(
                f"Choose {source_name} tags, add optional imported or manual data, "
                "apply same-time or pre-process conditions, preview, chart, "
                "and export."
            ),
        )
        header.pack(fill="x")

        saved_frame = ttk.LabelFrame(
            root,
            text="Saved configurations",
            padding=9,
        )
        saved_frame.pack(fill="x", pady=(0, 9))
        saved_frame.columnconfigure(0, weight=1)
        self.saved_config_var = tk.StringVar()
        self.saved_config_combo = ttk.Combobox(
            saved_frame,
            textvariable=self.saved_config_var,
            state="readonly",
        )
        self.saved_config_combo.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.saved_config_combo.bind(
            "<<ComboboxSelected>>",
            self._saved_config_selection_changed,
        )
        self.load_config_button = ttk.Button(
            saved_frame,
            text="Load",
            command=self._load_saved_config,
        )
        self.load_config_button.grid(row=0, column=1, padx=(0, 6))
        self.save_config_button = ttk.Button(
            saved_frame,
            text="Save as…",
            command=self._save_config_as,
        )
        self.save_config_button.grid(row=0, column=2, padx=(0, 6))
        self.update_config_button = ttk.Button(
            saved_frame,
            text="Update",
            command=self._update_saved_config,
        )
        self.update_config_button.grid(row=0, column=3, padx=(0, 6))
        self.manage_config_button = ttk.Button(
            saved_frame,
            text="View all…",
            command=self._open_saved_config_manager,
        )
        self.manage_config_button.grid(row=0, column=4)
        ttk.Label(
            saved_frame,
            text=(
                "Saves tags, dates, conditions, and embedded imported/manual "
                "values. Saved configurations stay on this computer."
            ),
            style="Sub.TLabel",
        ).grid(row=1, column=0, columnspan=5, sticky="w", pady=(6, 0))

        source_frame = ttk.LabelFrame(root, text="1. Data source and time range", padding=10)
        source_frame.pack(fill="x")
        ttk.Label(source_frame, text="Source").grid(row=0, column=0, sticky="w")
        self.source_var = tk.StringVar(value=SOURCES["live"].label)
        self.source_combo = ttk.Combobox(
            source_frame,
            textvariable=self.source_var,
            values=list(self.source_by_label),
            state="readonly",
            width=36,
        )
        self.source_combo.grid(row=1, column=0, sticky="ew", padx=(0, 14))
        self.source_combo.bind("<<ComboboxSelected>>", lambda _event: self._load_source())

        ttk.Label(source_frame, text="Start").grid(row=0, column=1, sticky="w")
        self.start_var = tk.StringVar()
        start_controls = ttk.Frame(source_frame)
        start_controls.grid(
            row=1,
            column=1,
            sticky="ew",
            padx=(0, 14),
        )
        start_controls.columnconfigure(0, weight=1)
        self.start_entry = ttk.Entry(
            start_controls,
            textvariable=self.start_var,
            width=24,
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
        ttk.Label(source_frame, text="End").grid(row=0, column=2, sticky="w")
        self.end_var = tk.StringVar()
        end_controls = ttk.Frame(source_frame)
        end_controls.grid(row=1, column=2, sticky="ew")
        end_controls.columnconfigure(0, weight=1)
        self.end_entry = ttk.Entry(
            end_controls,
            textvariable=self.end_var,
            width=24,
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
        self.start_var.trace_add("write", self._date_range_changed)
        self.end_var.trace_add("write", self._date_range_changed)
        self.start_entry.bind(
            "<FocusIn>",
            lambda _event: self._remember_time_range(),
        )
        self.end_entry.bind(
            "<FocusIn>",
            lambda _event: self._remember_time_range(),
        )

        quick_time = ttk.Frame(source_frame)
        quick_time.grid(
            row=2,
            column=0,
            columnspan=3,
            sticky="w",
            pady=(7, 0),
        )
        ttk.Label(quick_time, text="Quick range ending now:").pack(side="left")
        self.last_hour_button = ttk.Button(
            quick_time,
            text="1 hour",
            command=lambda: self._use_recent_range(timedelta(hours=1)),
        )
        self.last_hour_button.pack(side="left", padx=(7, 0))
        self.last_8_hours_button = ttk.Button(
            quick_time,
            text="8 hours",
            command=lambda: self._use_recent_range(timedelta(hours=8)),
        )
        self.last_8_hours_button.pack(side="left", padx=(5, 0))
        self.last_24_hours_button = ttk.Button(
            quick_time,
            text="24 hours",
            command=lambda: self._use_recent_range(timedelta(hours=24)),
        )
        self.last_24_hours_button.pack(side="left", padx=(5, 0))
        self.last_7_days_button = ttk.Button(
            quick_time,
            text="7 days",
            command=lambda: self._use_recent_range(timedelta(days=7)),
        )
        self.last_7_days_button.pack(side="left", padx=(5, 0))
        self.undo_time_button = ttk.Button(
            quick_time,
            text="Undo time edit",
            command=self._restore_time_range,
        )
        self.undo_time_button.pack(side="left", padx=(10, 0))
        interval_controls = ttk.Frame(source_frame)
        interval_controls.grid(
            row=3,
            column=0,
            columnspan=3,
            sticky="w",
            pady=(7, 0),
        )
        self.trend_interval_combo = build_trend_interval_selector(
            interval_controls,
            self.trend_interval_var,
            self._trend_interval_changed,
        )
        ttk.Label(
            interval_controls,
            text=(
                "Choose a preset or type a value such as 10 minutes. "
                "Used by charts, calculations, preview, and exported data."
            ),
            style="Sub.TLabel",
        ).pack(side="left", padx=(8, 0))
        initial_source = (
            "live Aspen IP.21"
            if self.repository.is_live
            else self.repository.source.label
        )
        self.coverage_var = tk.StringVar(value=f"Loading {initial_source}…")
        ttk.Label(source_frame, textvariable=self.coverage_var, style="Sub.TLabel").grid(
            row=4, column=0, columnspan=3, sticky="w", pady=(7, 0)
        )
        source_frame.columnconfigure(0, weight=2)
        source_frame.columnconfigure(1, weight=1)
        source_frame.columnconfigure(2, weight=1)

        import_frame = ttk.LabelFrame(
            root,
            text="2. Optional imported or manual data",
            padding=9,
        )
        import_frame.pack(fill="x", pady=(9, 0))
        import_frame.columnconfigure(0, weight=1)
        import_buttons = ttk.Frame(import_frame)
        import_buttons.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        import_add_buttons = ttk.Frame(import_buttons)
        import_add_buttons.pack(fill="x")
        import_manage_buttons = ttk.Frame(import_buttons)
        import_manage_buttons.pack(fill="x", pady=(6, 0))
        self.import_file_button = ttk.Button(
            import_add_buttons,
            text="Import data file…",
            command=self._import_file,
            style="PL.Toolbar.TButton",
        )
        self.import_file_button.pack(side="left")
        self.manual_entry_button = ttk.Button(
            import_add_buttons,
            text="Add manual data…",
            command=self._add_manual_data,
            style="PL.Toolbar.TButton",
        )
        self.manual_entry_button.pack(side="left", padx=(6, 0))
        self.event_entry_button = ttk.Button(
            import_add_buttons,
            text="Add event...",
            command=self._add_event,
            style="PL.Toolbar.TButton",
        )
        self.event_entry_button.pack(side="left", padx=(6, 0))
        self.formula_button = ttk.Button(
            import_add_buttons,
            text="Calculated values…",
            command=self._edit_formulas,
            style="PL.Toolbar.TButton",
        )
        self.formula_button.pack(side="left", padx=(6, 0))
        self.u_value_button = ttk.Button(
            import_add_buttons,
            text="Configured U-values…",
            command=self._select_configured_u_values,
            style="PL.Toolbar.TButton",
        )
        self.u_value_button.pack(side="left", padx=(6, 0))
        self.edit_import_button = ttk.Button(
            import_manage_buttons,
            text="Edit selected data…",
            command=self._edit_import,
            style="PL.Toolbar.TButton",
        )
        self.edit_import_button.pack(side="left", padx=(6, 0))
        self.remove_import_button = ttk.Button(
            import_manage_buttons,
            text="Remove selected data",
            command=self._remove_import,
            style="PL.Danger.TButton",
        )
        self.remove_import_button.pack(side="left", padx=(6, 0))
        self.clear_imports_button = ttk.Button(
            import_manage_buttons,
            text="Remove all data",
            command=self._clear_imports,
            style="PL.Danger.TButton",
        )
        self.clear_imports_button.pack(side="left", padx=(6, 0))
        self.import_tree = ttk.Treeview(
            import_frame,
            columns=("type", "file", "rows", "fields"),
            show="headings",
            height=3,
        )
        for column, label, width in (
            ("type", "Type", 90),
            ("file", "File", 330),
            ("rows", "Rows", 80),
            ("fields", "Available fields", 110),
        ):
            self.import_tree.heading(column, text=label)
            self.import_tree.column(column, width=width, anchor="w")
        self.import_tree.grid(row=1, column=0, sticky="ew")
        self.import_tree.bind(
            "<Double-Button-1>",
            lambda _event: self._edit_import(),
        )
        ttk.Label(
            import_frame,
            text=(
                "Imported files and manual entries can be edited row by row, added "
                "to a saved configuration, plotted directly, or used in calculated "
                "values. Text fields appear as labeled timestamp markers; numeric "
                "fields use the same conditions as historian tags. Times are matched "
                "by minute. Events are kept here as timestamped text values."
            ),
            style="Sub.TLabel",
            wraplength=1040,
        ).grid(row=2, column=0, sticky="w", pady=(6, 0))

        middle = ttk.Frame(root)
        middle.pack(fill="both", expand=True, pady=10)
        middle.columnconfigure(0, weight=3)
        middle.columnconfigure(1, weight=2)
        middle.rowconfigure(0, weight=1)

        tags_frame = ttk.LabelFrame(middle, text="3. Values to show", padding=10)
        tags_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        tags_frame.columnconfigure(0, weight=1)
        tags_frame.columnconfigure(2, weight=1)
        tags_frame.rowconfigure(2, weight=1)
        ttk.Label(tags_frame, text="Search live and imported fields").grid(row=0, column=0, sticky="w")
        self.tag_filter_var = tk.StringVar()
        self.tag_filter_var.trace_add("write", self._schedule_filter)
        self.tag_filter_entry = ttk.Entry(
            tags_frame,
            textvariable=self.tag_filter_var,
        )
        self.tag_filter_entry.grid(
            row=1,
            column=0,
            sticky="ew",
            pady=(3, 6),
        )
        ttk.Label(tags_frame, text="Selected values").grid(row=0, column=2, rowspan=2, sticky="sw", pady=(0, 6))

        available_box = ttk.Frame(tags_frame)
        available_box.grid(row=2, column=0, sticky="nsew")
        self.available_list = tk.Listbox(available_box, selectmode="extended", exportselection=False)
        style_lenz_listbox(self.available_list)
        available_scroll = ttk.Scrollbar(available_box, command=self.available_list.yview)
        self.available_list.configure(yscrollcommand=available_scroll.set)
        self.available_list.pack(side="left", fill="both", expand=True)
        available_scroll.pack(side="right", fill="y")
        self.available_list.bind("<Double-Button-1>", lambda _event: self._add_selected())

        move_buttons = ttk.Frame(tags_frame)
        move_buttons.grid(row=2, column=1, padx=8)
        self.add_selected_button = ttk.Button(
            move_buttons,
            text="Add →",
            command=self._add_selected,
        )
        self.add_selected_button.pack(pady=3)
        self.remove_selected_button = ttk.Button(
            move_buttons,
            text="← Remove",
            command=self._remove_selected,
        )
        self.remove_selected_button.pack(pady=3)
        self.clear_selected_button = ttk.Button(
            move_buttons,
            text="Clear all",
            command=self._clear_selected_tags,
        )
        self.clear_selected_button.pack(pady=(10, 3))

        selected_box = ttk.Frame(tags_frame)
        selected_box.grid(row=2, column=2, sticky="nsew")
        self.selected_list = tk.Listbox(selected_box, selectmode="extended", exportselection=False)
        style_lenz_listbox(self.selected_list)
        selected_scroll = ttk.Scrollbar(selected_box, command=self.selected_list.yview)
        self.selected_list.configure(yscrollcommand=selected_scroll.set)
        self.selected_list.pack(side="left", fill="both", expand=True)
        selected_scroll.pack(side="right", fill="y")
        self.selected_list.bind("<Double-Button-1>", lambda _event: self._remove_selected())

        import_frame = ttk.LabelFrame(tags_frame, text="Paste or drag exact tags", padding=7)
        import_frame.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        import_frame.columnconfigure(0, weight=1)
        ttk.Label(import_frame, text="Drop or paste:", style="Sub.TLabel").grid(
            row=0,
            column=0,
            columnspan=4,
            sticky="w",
        )
        self.tag_import_text = tk.Text(import_frame, height=2, wrap="none", undo=True)
        self.tag_import_text.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        self.paste_tags_button = ttk.Button(
            import_frame,
            text="Paste clipboard",
            command=self._paste_tag_clipboard,
        )
        self.paste_tags_button.grid(
            row=1, column=1, padx=(7, 4), pady=(4, 0)
        )
        self.add_tags_button = ttk.Button(
            import_frame,
            text="Add tags",
            command=self._add_imported_tag_text,
        )
        self.add_tags_button.grid(
            row=1, column=2, pady=(4, 0)
        )
        self.clear_tag_text_button = ttk.Button(
            import_frame,
            text="Clear text",
            command=self._clear_tag_import_text,
        )
        self.clear_tag_text_button.grid(
            row=1, column=3, padx=(4, 0), pady=(4, 0)
        )
        self.tag_import_text.bind("<Control-Return>", lambda _event: self._add_imported_tag_text())
        if DRAG_DROP_AVAILABLE:
            self.tag_import_text.drop_target_register(DND_TEXT)
            self.tag_import_text.dnd_bind("<<Drop>>", self._handle_tag_drop)

        condition_frame = ttk.LabelFrame(
            middle,
            text="4. Conditions",
            padding=10,
        )
        condition_frame.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
        condition_frame.columnconfigure(0, weight=1)
        condition_frame.rowconfigure(2, weight=1)
        ttk.Label(
            condition_frame,
            text=(
                "Same-time conditions match the output timestamp. Pre-process "
                "conditions keep points shortly after an earlier match and all apply."
            ),
            style="Sub.TLabel",
            wraplength=390,
        ).grid(row=0, column=0, sticky="w", pady=(0, 6))
        condition_logic = ttk.Frame(condition_frame)
        condition_logic.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        condition_logic.columnconfigure(1, weight=1)
        ttk.Label(condition_logic, text="Same-time logic").grid(
            row=0, column=0, sticky="w", padx=(0, 8)
        )
        self.condition_match_mode_combo = ttk.Combobox(
            condition_logic,
            textvariable=self.condition_match_mode_var,
            values=tuple(CONDITION_MATCH_MODES_BY_LABEL),
            state="readonly",
            width=16,
        )
        self.condition_match_mode_combo.grid(row=0, column=1, sticky="w")
        self.condition_match_mode_combo.bind(
            "<<ComboboxSelected>>",
            self._condition_match_mode_changed,
        )
        self.condition_tree = ttk.Treeview(
            condition_frame,
            columns=("type", "tag", "operator", "value", "window"),
            show="headings",
            height=10,
        )
        for column, label, width in (
            ("type", "Type", 78),
            ("tag", "Tag", 105),
            ("operator", "Op", 45),
            ("value", "Value", 65),
            ("window", "Prior window", 82),
        ):
            self.condition_tree.heading(column, text=label)
            self.condition_tree.column(column, width=width, anchor="w")
        self.condition_tree.grid(row=2, column=0, sticky="nsew")
        self.condition_tree.bind("<Double-Button-1>", self._edit_condition)
        condition_buttons = ttk.Frame(condition_frame)
        condition_buttons.grid(row=3, column=0, sticky="ew", pady=(8, 0))
        condition_buttons.columnconfigure((0, 1), weight=1)
        self.add_condition_button = ttk.Button(
            condition_buttons,
            text="Add condition",
            command=self._add_condition,
        )
        self.add_condition_button.grid(row=0, column=0, sticky="ew", padx=(0, 3))
        self.add_preprocess_condition_button = ttk.Button(
            condition_buttons,
            text="Add pre-process...",
            command=self._add_preprocess_condition,
        )
        self.add_preprocess_condition_button.grid(
            row=0,
            column=1,
            sticky="ew",
            padx=(3, 0),
        )
        self.remove_condition_button = ttk.Button(
            condition_buttons,
            text="Remove",
            command=self._remove_condition,
        )
        self.remove_condition_button.grid(
            row=1,
            column=0,
            sticky="ew",
            padx=(0, 3),
            pady=(5, 0),
        )
        self.clear_conditions_button = ttk.Button(
            condition_buttons,
            text="Clear all",
            command=self._clear_conditions,
        )
        self.clear_conditions_button.grid(
            row=1,
            column=1,
            sticky="ew",
            padx=(3, 0),
            pady=(5, 0),
        )

        actions = ttk.Frame(root)
        actions.pack(fill="x", pady=(0, 8))
        self.run_button = ttk.Button(
            actions,
            text="Show matching data",
            command=self._run_query,
            style="PL.Primary.TButton",
        )
        self.run_button.pack(side="left")
        self.cancel_button = ttk.Button(
            actions,
            text="Cancel",
            command=self._cancel_operation,
            state="disabled",
        )
        self.cancel_button.pack(side="left", padx=(8, 0))
        self.plot_button = ttk.Button(
            actions,
            text="Customize charts…",
            command=self._open_plot,
            state="disabled",
        )
        self.plot_button.pack(side="left", padx=(8, 0))
        self.export_button = ttk.Button(actions, text="Export to Excel…", command=self._export, state="disabled")
        self.export_button.pack(side="left", padx=8)
        ttk.Label(
            actions,
            text=(
                f"Limits: {MAX_SELECTED_TAGS} identities | "
                f"{MAX_LIVE_QUERY_VALUES:,} estimated live values | "
                f"{MAX_EXCEL_EXPORT_ROWS:,} export rows"
            ),
            style="Sub.TLabel",
        ).pack(side="right")

        result_frame = ttk.LabelFrame(root, text=f"Preview (first {PREVIEW_ROW_LIMIT:,} rows)", padding=8)
        result_frame.pack(fill="both", expand=True)
        result_frame.columnconfigure(0, weight=1)
        result_frame.rowconfigure(0, weight=1)
        self.result_tree = ttk.Treeview(result_frame, columns=OUTPUT_COLUMNS, show="headings", height=9)
        widths = (145, 115, 100, 80, 120, 300, 105, 145, 145)
        for column, width in zip(OUTPUT_COLUMNS, widths):
            self.result_tree.heading(column, text=column.replace("_", " ").title())
            self.result_tree.column(column, width=width, anchor="w", stretch=column == "description")
        result_y = ttk.Scrollbar(result_frame, orient="vertical", command=self.result_tree.yview)
        result_x = ttk.Scrollbar(result_frame, orient="horizontal", command=self.result_tree.xview)
        self.result_tree.configure(yscrollcommand=result_y.set, xscrollcommand=result_x.set)
        self.result_tree.grid(row=0, column=0, sticky="nsew")
        result_y.grid(row=0, column=1, sticky="ns")
        result_x.grid(row=1, column=0, sticky="ew")

        self.status_var = tk.StringVar(value="Ready")
        self.status_label = ttk.Label(
            root,
            textvariable=self.status_var,
            style="Status.TLabel",
        )
        self.status_label.pack(anchor="w", pady=(6, 0))

        self._mutation_widgets = (
            self.load_config_button,
            self.save_config_button,
            self.update_config_button,
            self.manage_config_button,
            self.start_entry,
            self.end_entry,
            self.start_picker_button,
            self.end_picker_button,
            self.last_hour_button,
            self.last_8_hours_button,
            self.last_24_hours_button,
            self.last_7_days_button,
            self.undo_time_button,
            self.trend_interval_combo,
            self.import_file_button,
            self.manual_entry_button,
            self.event_entry_button,
            self.formula_button,
            self.u_value_button,
            self.edit_import_button,
            self.remove_import_button,
            self.clear_imports_button,
            self.tag_filter_entry,
            self.available_list,
            self.selected_list,
            self.add_selected_button,
            self.remove_selected_button,
            self.clear_selected_button,
            self.tag_import_text,
            self.paste_tags_button,
            self.add_tags_button,
            self.clear_tag_text_button,
            self.add_condition_button,
            self.add_preprocess_condition_button,
            self.remove_condition_button,
            self.clear_conditions_button,
        )

    def _refresh_saved_configs(self, selected_path: Path | None = None) -> None:
        self.saved_config_paths = {
            label: path
            for label, path in list_session_configs(
                SAVED_SESSION_DIR,
            ).items()
            if not is_no_saved_config(label)
        }
        labels = list(self.saved_config_paths)
        self.saved_config_combo.configure(
            values=saved_config_selector_values(labels)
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
        self._update_saved_config_actions()

    def _selected_config_path(self) -> Path | None:
        return self.saved_config_paths.get(self.saved_config_var.get())

    def _saved_config_selection_changed(
        self,
        _event: tk.Event | None = None,
    ) -> None:
        if is_no_saved_config(self.saved_config_var.get()):
            self.active_config_path = None
        self._update_saved_config_actions()

    def _update_saved_config_actions(self) -> None:
        state = (
            "normal"
            if not self._busy and self._selected_config_path() is not None
            else "disabled"
        )
        for button in (
            self.load_config_button,
            self.update_config_button,
        ):
            button.configure(state=state)

    def _open_saved_config_manager(self) -> None:
        existing = self.saved_config_manager
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.lift()
                    existing.focus_force()
                    return
            except tk.TclError:
                pass
        self._refresh_saved_configs()
        self.saved_config_manager = SavedConfigurationsDialog(self)

    def _current_session(self, name: str) -> SessionConfig:
        start = parse_datetime(self.start_var.get())
        end = parse_datetime(self.end_var.get(), end_of_day=True)
        if end < start:
            raise ValueError("End date/time must be on or after the start date/time.")
        return SessionConfig(
            name=name.strip(),
            source_label=self.source_var.get(),
            start_text=self.start_var.get().strip(),
            end_text=self.end_var.get().strip(),
            selected_tags=tuple(self.selected_tags),
            conditions=tuple(self.conditions),
            imports=tuple(self.imports),
            preprocess_conditions=tuple(self.preprocess_conditions),
            condition_match_mode=self._condition_match_mode(),
            sample_seconds=trend_interval_seconds(
                self.trend_interval_var.get()
            ),
            u_value_equipment_ids=tuple(self.u_value_equipment_ids),
            formulas=tuple(self.formulas),
            plot_styles=tuple(
                SeriesStyle(identity, style)
                for identity in (
                    *self.selected_tags,
                    *configured_u_identities(self.u_value_equipment_ids),
                    *(formula.identity for formula in self.formulas),
                )
                if (style := self.series_styles.get(identity.key, PLOT_STYLE_LINE))
                != PLOT_STYLE_LINE
            ),
        )

    def _save_config_as(self) -> None:
        name = simpledialog.askstring(
            "Save configuration",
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
            path = SAVED_SESSION_DIR / safe_session_filename(name)
            if path.exists() and not messagebox.askyesno(
                "Replace configuration",
                f"A configuration named {name!r} already exists. Replace it?",
                parent=self,
            ):
                return
            save_session_config(path, self._current_session(name))
        except Exception as exc:
            messagebox.showerror("Save configuration", str(exc), parent=self)
            return
        self.active_config_path = path
        self._refresh_saved_configs(path)
        self.status_var.set(f"Saved configuration {name!r}")

    def _update_saved_config(self) -> None:
        path = self._selected_config_path()
        if path is None:
            messagebox.showwarning(
                "Update configuration",
                "Choose a saved configuration first, or use Save as…",
                parent=self,
            )
            return
        name = self.saved_config_var.get()
        try:
            save_session_config(path, self._current_session(name))
        except Exception as exc:
            messagebox.showerror("Update configuration", str(exc), parent=self)
            return
        self.active_config_path = path
        self._refresh_saved_configs(path)
        self.status_var.set(f"Updated configuration {name!r}")

    def _delete_saved_config(self, *, parent: tk.Misc | None = None) -> bool:
        dialog_parent = parent if parent is not None else self
        path = self._selected_config_path()
        if path is None:
            messagebox.showwarning(
                "Delete configuration",
                "Choose a saved configuration first.",
                parent=dialog_parent,
            )
            return False
        name = self.saved_config_var.get()
        if not messagebox.askyesno(
            "Delete configuration",
            f"Delete the saved configuration {name!r}?",
            parent=dialog_parent,
        ):
            return False
        try:
            path.unlink()
        except OSError as exc:
            messagebox.showerror(
                "Delete configuration",
                str(exc),
                parent=dialog_parent,
            )
            return False
        if self.active_config_path == path:
            self.active_config_path = None
        self._refresh_saved_configs()
        self.status_var.set(f"Deleted configuration {name!r}")
        return True

    def _load_saved_config(self) -> bool:
        path = self._selected_config_path()
        if path is None:
            messagebox.showwarning(
                "Load configuration",
                "Choose a saved configuration first.",
                parent=self,
            )
            return False
        try:
            session = load_session_config(path)
        except Exception as exc:
            messagebox.showerror("Load configuration", str(exc), parent=self)
            return False
        self._pending_session = session
        self._pending_session_path = path
        if session.source_label in self.source_by_label:
            self.source_var.set(session.source_label)
        self._load_source()
        return True

    def _apply_pending_session(self) -> None:
        session = self._pending_session
        if session is None:
            return
        pending_path = self._pending_session_path
        self._pending_session = None
        self._pending_session_path = None
        self.active_config_path = pending_path
        self.start_var.set(session.start_text)
        self.end_var.set(session.end_text)
        self.trend_interval_var.set(
            trend_interval_label(session.sample_seconds)
        )
        self.condition_match_mode_var.set(
            CONDITION_MATCH_LABELS[session.condition_match_mode]
        )
        self.selected_tags, missing_selected = resolve_saved_identities(
            session.selected_tags,
            self.tags,
        )
        identity_resolver = SavedIdentityResolver(self.tags)
        conditions: list[Condition] = []
        preprocess_conditions: list[PreprocessCondition] = []
        missing_conditions: list[TagIdentity] = []
        for saved in session.conditions:
            identity = identity_resolver.resolve(saved.identity)
            if identity is None:
                missing_conditions.append(saved.identity)
            elif identity.numeric:
                conditions.append(
                    Condition(identity, saved.operator, saved.value)
                )
        for saved in session.preprocess_conditions:
            condition = saved.condition
            identity = identity_resolver.resolve(condition.identity)
            if identity is None:
                missing_conditions.append(condition.identity)
            elif identity.numeric:
                preprocess_conditions.append(
                    PreprocessCondition(
                        Condition(identity, condition.operator, condition.value),
                        saved.lookback,
                    )
                )
        self.conditions = conditions
        self.preprocess_conditions = preprocess_conditions
        self.u_value_equipment_ids = list(session.u_value_equipment_ids)
        resolved_formulas = tuple(
            replace(
                definition,
                variables=tuple(
                    replace(
                        variable,
                        identity=(
                            identity_resolver.resolve(variable.identity)
                            or variable.identity
                        ),
                    )
                    for variable in definition.variables
                ),
            )
            for definition in session.formulas
        )
        formula_warning: str | None = None
        try:
            self.formulas = list(
                validate_formula_definitions(
                    resolved_formulas,
                    (
                        *tuple(tag for tag in self.selected_tags if tag.numeric),
                        *configured_u_identities(self.u_value_equipment_ids),
                    ),
                )
            )
        except ValueError as exc:
            self.formulas = []
            formula_warning = str(exc)
        self.series_styles = {
            (
                identity_resolver.resolve(item.identity) or item.identity
            ).key: normalize_plot_style(item.style)
            for item in session.plot_styles
        }
        for formula in self.formulas:
            self.series_styles.setdefault(
                formula.identity.key,
                normalize_plot_style(formula.plot_style),
            )
        self._refresh_selected()
        self._refresh_available()
        self._refresh_conditions()
        self._refresh_formula_button()
        self._refresh_u_value_button()
        self._invalidate_results()
        missing = [*missing_selected, *missing_conditions]
        self.status_var.set(
            f"Loaded configuration {session.name!r}: "
            f"{len(self.selected_tags):,} tags and {len(self.imports):,} data sources"
        )
        if session.source_label and session.source_label not in self.source_by_label:
            messagebox.showwarning(
                "Load configuration",
                f"The saved source {session.source_label!r} is unavailable. "
                f"Using {self.source_var.get()!r} instead.",
                parent=self,
            )
        if missing:
            examples = ", ".join(tag.tag for tag in missing[:8])
            messagebox.showwarning(
                "Load configuration",
                f"{len(missing)} saved tag reference(s) are not available in the "
                f"current source and were skipped: {examples}",
                parent=self,
            )
        if formula_warning:
            messagebox.showwarning(
                "Load configuration",
                "Calculated values were not loaded because their inputs are no "
                f"longer complete: {formula_warning}",
                parent=self,
            )

    def _set_busy(
        self,
        busy: bool,
        message: str,
        *,
        cancelable: bool = False,
    ) -> None:
        self._busy = busy
        self._operation_cancelable = bool(busy and cancelable)
        self.run_button.configure(state="disabled" if busy else "normal")
        self.cancel_button.configure(
            state="normal" if self._operation_cancelable else "disabled"
        )
        self.source_combo.configure(state="disabled" if busy else "readonly")
        self.saved_config_combo.configure(
            state="disabled" if busy else "readonly"
        )
        for widget in self._mutation_widgets:
            widget.configure(state="disabled" if busy else "normal")
        if not busy:
            self.trend_interval_combo.configure(state="normal")
        if not busy:
            self._update_saved_config_actions()
        if busy:
            self.plot_button.configure(state="disabled")
            self.export_button.configure(state="disabled")
        elif self.last_request and self.last_summary:
            self.plot_button.configure(state="normal")
            self.export_button.configure(state="normal")
        plot_window = self.__dict__.get("plot_window")
        if plot_window is not None:
            try:
                if plot_window.winfo_exists():
                    plot_window.set_excel_export_busy(busy)
            except tk.TclError:
                self.plot_window = None
        self.status_var.set(message)

    def _cancel_operation(self) -> None:
        if not self._busy or not self._operation_cancelable:
            return
        self._cancel_requested = True
        self._operation_cancelable = False
        self.cancel_button.configure(state="disabled")
        self.status_var.set("Cancelling the historian query…")
        self.repository.cancel_active_operation()

    def _on_close(self) -> None:
        if self._busy:
            if self._cancel_requested:
                self.destroy()
                return
            if self._operation_cancelable and messagebox.askyesno(
                "Close LENZ",
                "A historian query is running. Cancel it and close this window?",
                parent=self,
            ):
                self._cancel_requested = True
                self.repository.cancel_active_operation()
                self.destroy()
                return
            if not self._operation_cancelable:
                messagebox.showwarning(
                    "LENZ",
                    "A setup or file operation is still running. Wait for it to "
                    "finish before closing LENZ.",
                    parent=self,
                )
            return
        self._close_plot()
        self.repository.close()
        self.destroy()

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

    def _pick_datetime(self, variable: tk.StringVar, title: str) -> None:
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

    def _date_range_changed(self, *_args) -> None:
        if self.last_request is not None:
            self._invalidate_results()

    def _background(
        self,
        message: str,
        job: Callable,
        on_success: Callable,
        *,
        on_error: Callable[[Exception, str], None] | None = None,
        cancelable: bool = False,
    ) -> None:
        if cancelable:
            self._set_busy(True, message, cancelable=True)
        else:
            self._set_busy(True, message)

        def worker() -> None:
            try:
                result = job()
            except Exception as exc:
                details = traceback.format_exc()
                callback = on_error or self._background_error
                self.after(
                    0,
                    lambda error=exc, trace=details: callback(error, trace),
                )
            else:
                def deliver_success() -> None:
                    try:
                        on_success(result)
                    except Exception as exc:
                        details = traceback.format_exc()
                        callback = on_error or self._background_error
                        callback(exc, details)

                self.after(0, deliver_success)

        threading.Thread(target=worker, daemon=True).start()

    def _background_error(self, exc: Exception, details: str) -> None:
        if self._cancel_requested or isinstance(exc, QueryCancelledError):
            self._cancel_requested = False
            self._set_busy(False, "Historian query cancelled")
            return
        if isinstance(exc, LocalQueryTimeoutError):
            self._set_busy(False, "Historian query stopped at the local safety limit")
            messagebox.showwarning("LENZ", str(exc), parent=self)
            return
        self._set_busy(False, "Operation failed")
        messagebox.showerror("LENZ", f"{exc}\n\nTechnical details:\n{details[-1800:]}", parent=self)

    def _post_background_status(self, message: str) -> None:
        try:
            self.after(0, lambda value=message: self.status_var.set(value))
        except (tk.TclError, RuntimeError):
            pass

    def _import_file(self) -> None:
        tabular_pattern = "*.csv *.tsv *.txt *.xls *.xlsx *.xlsm *.parquet"
        filetypes = [
            ("Tabular files", tabular_pattern),
            ("Excel workbook", "*.xls *.xlsx *.xlsm"),
            ("CSV or text", "*.csv *.tsv *.txt"),
            ("Parquet", "*.parquet"),
            ("All files", "*.*"),
        ]
        path_values = filedialog.askopenfilenames(
            parent=self,
            title="Choose one or more data files",
            filetypes=filetypes,
        )
        if not path_values:
            return
        if isinstance(path_values, str):
            selected_values = self.tk.splitlist(path_values)
        else:
            selected_values = tuple(path_values)

        existing_paths = {
            str(Path(item.original_path).resolve()).casefold()
            for item in self.imports
            if item.original_path
        }
        pending_paths: list[Path] = []
        duplicate_names: list[str] = []
        selected_paths: set[str] = set()
        for path_text in selected_values:
            path = Path(path_text)
            resolved_path = str(path.resolve()).casefold()
            if resolved_path in existing_paths or resolved_path in selected_paths:
                duplicate_names.append(path.name)
                continue
            selected_paths.add(resolved_path)
            pending_paths.append(path)
        if duplicate_names:
            messagebox.showwarning(
                "Data import",
                "Already loaded or selected more than once: "
                + ", ".join(dict.fromkeys(duplicate_names)),
                parent=self,
            )
        if not pending_paths:
            return

        selections: list[tuple[Path, ImportSelection]] = []
        for path in pending_paths:
            try:
                review = review_import(path, "data")
            except Exception as exc:
                messagebox.showerror(
                    "Data import",
                    f"No files were imported.\n\n{exc}",
                    parent=self,
                )
                return
            dialog = ImportReviewDialog(self, path, review)
            self.wait_window(dialog)
            if dialog.result is None:
                return
            selections.append((path, dialog.result))

        count = len(selections)
        self._background(
            (
                f"Reading {selections[0][0].name}…"
                if count == 1
                else f"Reading {count:,} data files…"
            ),
            lambda: tuple(
                load_transient_import(
                    path,
                    selection.kind,
                    timestamp_column=selection.timestamp_column,
                    included_columns=selection.included_columns,
                    aliases=selection.aliases,
                    units=selection.units,
                )
                for path, selection in selections
            ),
            self._imports_loaded,
        )

    def _add_manual_data(self) -> None:
        dialog = ManualDataDialog(self)
        self.wait_window(dialog)
        if dialog.result is not None:
            self._import_loaded(dialog.result)

    def _add_event(self) -> None:
        dialog = EventInputDialog(self)
        self.wait_window(dialog)
        if dialog.result is not None:
            self._import_loaded(dialog.result)

    def _edit_import(self) -> None:
        selected = self.import_tree.selection()
        if len(selected) != 1:
            messagebox.showwarning(
                "Edit data",
                "Select one imported file or manual dataset to edit.",
                parent=self,
            )
            return
        original = next(
            (item for item in self.imports if item.import_id == selected[0]),
            None,
        )
        if original is None:
            return
        dialog = ManualDataDialog(self, original)
        self.wait_window(dialog)
        if dialog.result is not None:
            self._replace_import(original, dialog.result)

    def _replace_import(
        self,
        original: TransientImport,
        replacement: TransientImport,
    ) -> None:
        new_tags_by_name = {tag.tag: tag for tag in replacement.tags}
        remapped_selected: list[TagIdentity] = []
        for tag in self.selected_tags:
            if tag.import_id != original.import_id:
                remapped_selected.append(tag)
            elif tag.tag in new_tags_by_name:
                remapped_selected.append(new_tags_by_name[tag.tag])
        remapped_conditions: list[Condition] = []
        for condition in self.conditions:
            if condition.identity.import_id != original.import_id:
                remapped_conditions.append(condition)
                continue
            identity = new_tags_by_name.get(condition.identity.tag)
            if identity is not None and identity.numeric:
                remapped_conditions.append(
                    Condition(identity, condition.operator, condition.value)
                )
        remapped_preprocess: list[PreprocessCondition] = []
        for item in self.preprocess_conditions:
            condition = item.condition
            if condition.identity.import_id != original.import_id:
                remapped_preprocess.append(item)
                continue
            identity = new_tags_by_name.get(condition.identity.tag)
            if identity is not None and identity.numeric:
                remapped_preprocess.append(
                    PreprocessCondition(
                        Condition(identity, condition.operator, condition.value),
                        item.lookback,
                    )
                )
        self.imports = [
            replacement if item.import_id == original.import_id else item
            for item in self.imports
        ]
        self.selected_tags = remapped_selected
        self.conditions = remapped_conditions
        self.preprocess_conditions = remapped_preprocess
        self.repository.set_imports(self.imports)
        self._refresh_imports()
        self._refresh_combined_tags()
        self._refresh_selected()
        self._refresh_conditions()
        self._invalidate_results()
        self.status_var.set(
            f"Updated {replacement.name}: {replacement.source_rows:,} values "
            f"and {len(replacement.tags):,} fields"
        )

    def _import_loaded(self, item: TransientImport) -> None:
        self._imports_loaded((item,))

    def _imports_loaded(self, items: tuple[TransientImport, ...]) -> None:
        if not items:
            self._set_busy(False, "No data files were added")
            return
        existing_ids = {item.import_id for item in self.imports}
        incoming_ids: set[str] = set()
        existing_keys = {
            tag.key
            for item in self.imports
            for tag in item.tags
        }
        incoming_keys: set[tuple[str, str, str]] = set()
        conflicts: list[str] = []
        for item in items:
            if item.import_id in existing_ids or item.import_id in incoming_ids:
                conflicts.append(item.name)
            incoming_ids.add(item.import_id)
            for tag in item.tags:
                if tag.key in existing_keys or tag.key in incoming_keys:
                    conflicts.append(item.name)
                incoming_keys.add(tag.key)
        if conflicts:
            self._set_busy(False, "Duplicate data was not added")
            messagebox.showerror(
                "Data import",
                "No files were added because these datasets duplicate data "
                "already in the window: "
                + ", ".join(dict.fromkeys(conflicts)),
                parent=self,
            )
            return
        self.imports.extend(items)
        self.repository.set_imports(self.imports)
        self._refresh_imports()
        self._refresh_combined_tags()
        source_rows = sum(item.source_rows for item in items)
        fields = sum(len(item.tags) for item in items)
        skipped_rows = sum(item.skipped_source_rows for item in items)
        if len(items) == 1:
            status = (
                f"Added {items[0].name}: {source_rows:,} rows and "
                f"{fields:,} fields"
            )
        else:
            status = (
                f"Added {len(items):,} data files: {source_rows:,} rows and "
                f"{fields:,} fields"
            )
        if skipped_rows:
            status += f"; skipped {skipped_rows:,} rows with invalid timestamps"
        self._set_busy(False, status)
        if skipped_rows:
            messagebox.showwarning(
                "Data import",
                f"Skipped {skipped_rows:,} source rows because their date/time "
                "values were blank or invalid. All other rows were imported.",
                parent=self,
            )

    def _refresh_imports(self) -> None:
        self.import_tree.delete(*self.import_tree.get_children())
        for item in self.imports:
            self.import_tree.insert(
                "",
                "end",
                iid=item.import_id,
                values=(
                    item.kind.title(),
                    item.name,
                    f"{item.source_rows:,}",
                    f"{len(item.tags):,}",
                ),
            )

    def _remove_import(self) -> None:
        selected = set(self.import_tree.selection())
        if not selected:
            messagebox.showwarning(
                "Remove data",
                "Select an imported file or manual dataset first.",
                parent=self,
            )
            return
        removed = [item for item in self.imports if item.import_id in selected]
        names = ", ".join(item.name for item in removed)
        if not messagebox.askyesno(
            "Remove data",
            f"Remove {names} from this window?",
            parent=self,
        ):
            return
        self.imports = [item for item in self.imports if item.import_id not in selected]
        self.selected_tags = [
            tag for tag in self.selected_tags if tag.import_id not in selected
        ]
        self.conditions = [
            condition
            for condition in self.conditions
            if condition.identity.import_id not in selected
        ]
        self.preprocess_conditions = [
            item
            for item in self.preprocess_conditions
            if item.condition.identity.import_id not in selected
        ]
        self.repository.set_imports(self.imports)
        self._refresh_imports()
        self._refresh_combined_tags()
        self._refresh_selected()
        self._refresh_conditions()
        self._invalidate_results()
        self.status_var.set(f"Removed {len(removed)} one-time data source(s)")

    def _clear_imports(self) -> None:
        if not self.imports:
            self.status_var.set("No imported or manual data to remove")
            return
        if not messagebox.askyesno(
            "Remove all data",
            (
                f"Remove all {len(self.imports):,} imported and manual "
                "data source(s) from this window?"
            ),
            parent=self,
        ):
            return
        import_ids = {item.import_id for item in self.imports}
        removed_count = len(self.imports)
        self.imports.clear()
        self.selected_tags = [
            tag for tag in self.selected_tags if tag.import_id not in import_ids
        ]
        self.conditions = [
            condition
            for condition in self.conditions
            if condition.identity.import_id not in import_ids
        ]
        self.preprocess_conditions = [
            item
            for item in self.preprocess_conditions
            if item.condition.identity.import_id not in import_ids
        ]
        self.repository.set_imports(self.imports)
        self._refresh_imports()
        self._refresh_combined_tags()
        self._refresh_selected()
        self._refresh_conditions()
        self._invalidate_results()
        self.status_var.set(
            f"Removed all {removed_count:,} one-time data source(s)"
        )

    def _refresh_combined_tags(self) -> None:
        imported_tags = [tag for item in self.imports for tag in item.tags]
        self.tags = [*self.live_tags, *imported_tags]
        self._apply_filter()

    def _load_source(self) -> None:
        source = self.source_by_label[self.source_var.get()]
        previous_repository = self.repository
        previous_source_label = self.repository.source.label
        previous_imports = list(self.imports)
        state_fields = (
            "live_tags",
            "tags",
            "filtered_tags",
            "selected_tags",
            "conditions",
            "preprocess_conditions",
            "last_request",
            "last_summary",
            "preview_rows",
            "preprocessed_rows",
            "chart_rows",
            "condition_matching_ranges",
            "u_value_rows",
            "calculated_rows",
            "plot_tags",
            "excel_plot_tags",
            "live_read_warning",
            "formulas",
            "series_styles",
            "u_value_equipment_ids",
            "active_config_path",
            "_pending_session",
            "_pending_session_path",
            "_time_range_history",
        )
        previous_state = {}
        for name in state_fields:
            if name not in self.__dict__:
                continue
            value = self.__dict__[name]
            if isinstance(value, list):
                value = list(value)
            elif isinstance(value, dict):
                value = dict(value)
            previous_state[name] = value
        previous_variables = {}
        for name in (
            "start_var",
            "end_var",
            "coverage_var",
            "status_var",
            "condition_match_mode_var",
        ):
            variable = self.__dict__.get(name)
            if variable is not None:
                try:
                    previous_variables[name] = variable.get()
                except Exception:  # noqa: BLE001
                    pass
        previous_result_rows = []
        result_tree = self.__dict__.get("result_tree")
        if result_tree is not None:
            previous_result_rows = [
                result_tree.item(item, "values")
                for item in result_tree.get_children()
            ]
        candidate_imports = (
            list(self._pending_session.imports)
            if self._pending_session is not None
            else list(self.imports)
        )
        candidate_repository = HistorianRepository(source)
        candidate_repository.set_imports(candidate_imports)

        def load():
            return load_source_data(candidate_repository)

        def loaded(result) -> None:
            try:
                self._close_plot()
                self.repository = candidate_repository
                self.imports = candidate_imports
                self._reset_for_loaded_source()
                self._source_loaded(result)
            except Exception:
                self.repository = previous_repository
                self.imports = previous_imports
                for name, value in previous_state.items():
                    setattr(self, name, value)
                for name, value in previous_variables.items():
                    try:
                        self.__dict__[name].set(value)
                    except Exception:  # noqa: BLE001
                        pass
                for callback_name in (
                    "_refresh_imports",
                    "_apply_filter",
                    "_refresh_selected",
                    "_refresh_conditions",
                    "_refresh_formula_button",
                    "_refresh_u_value_button",
                ):
                    callback = getattr(self, callback_name, None)
                    if callback is not None:
                        try:
                            callback()
                        except Exception:  # noqa: BLE001
                            pass
                result_tree = self.__dict__.get("result_tree")
                if result_tree is not None:
                    try:
                        result_tree.delete(*result_tree.get_children())
                        for values in previous_result_rows:
                            result_tree.insert("", "end", values=values)
                    except Exception:  # noqa: BLE001
                        pass
                raise
            else:
                try:
                    previous_repository.close()
                except Exception:  # noqa: BLE001
                    # The candidate is already committed and usable. Failure to
                    # clean up the superseded repository must not roll back or
                    # close the newly active source.
                    pass

        def failed(exc: Exception, details: str) -> None:
            try:
                candidate_repository.close()
            except Exception:  # noqa: BLE001
                pass
            finally:
                self.source_var.set(previous_source_label)
                self._pending_session = None
                self._pending_session_path = None
                self._background_error(exc, details)

        action = (
            "Connecting and reading live IP.21 tags…"
            if candidate_repository.is_live
            else f"Opening {candidate_repository.source.label}…"
        )
        self._background(
            action,
            load,
            loaded,
            on_error=failed,
        )

    def _reset_for_loaded_source(self) -> None:
        self.live_tags = []
        self.tags = []
        self.filtered_tags = []
        self.selected_tags = []
        self.conditions = []
        self.preprocess_conditions = []
        self.condition_match_mode_var.set(
            CONDITION_MATCH_LABELS[CONDITION_MATCH_ALL]
        )
        self.last_request = None
        self.last_summary = None
        self.preview_rows = ()
        self.preprocessed_rows = ()
        self.chart_rows = ()
        self.condition_matching_ranges = ()
        self.u_value_rows = ()
        self.calculated_rows = ()
        self.plot_tags = ()
        self.excel_plot_tags = ()
        self.live_read_warning = None
        self.available_list.delete(0, "end")
        self.selected_list.delete(0, "end")
        self._refresh_conditions()
        self.result_tree.delete(*self.result_tree.get_children())
        self._refresh_imports()

    def _source_loaded(self, result) -> None:
        (start, end, rows), tags, live_warning = result
        self.live_read_warning = live_warning
        self.live_tags = tags
        self._refresh_combined_tags()
        if start and end:
            self.start_var.set(start.strftime("%Y-%m-%d %H:%M:%S"))
            self.end_var.set(end.strftime("%Y-%m-%d %H:%M:%S"))
            if self.repository.is_live:
                if live_warning:
                    self.coverage_var.set(
                        f"Searchable tag list ready • {len(tags):,} exact tags • "
                        f"value reads are unavailable: {live_warning}"
                    )
                else:
                    self.coverage_var.set(
                        f"Live IP.21 is ready • {len(tags):,} tag identities • "
                        "showing the last 24 hours by default; change the dates as needed"
                    )
            else:
                self.coverage_var.set(
                    f"Read-only snapshot is ready • {len(tags):,} tag identities • "
                    f"{start:%Y-%m-%d %H:%M} through {end:%Y-%m-%d %H:%M}"
                )
        else:
            self.coverage_var.set(f"{self.repository.source.label} is ready.")
        if live_warning:
            self._set_busy(
                False,
                "The searchable tag list loaded, but live historian values are unavailable.",
            )
        else:
            self._set_busy(
                False,
                f"Loaded {len(tags):,} tag identities from {self.repository.source.label}",
            )
        self._apply_pending_session()
        self._remember_time_range()

    def _schedule_filter(self, *_args) -> None:
        if self._filter_after_id:
            self.after_cancel(self._filter_after_id)
        self._filter_after_id = self.after(150, self._apply_filter)

    def _apply_filter(self) -> None:
        self._filter_after_id = None
        needle = self.tag_filter_var.get().strip().casefold()
        self.filtered_tags = [
            tag
            for tag in self.tags
            if not needle
            or needle in tag.tag.casefold()
            or needle in tag.description.casefold()
            or needle in tag.area.casefold()
            or needle in tag.units.casefold()
        ]
        self._refresh_available()

    def _refresh_available(self) -> None:
        self.available_list.delete(0, "end")
        selected_keys = {tag.key for tag in self.selected_tags}
        for tag in self.filtered_tags:
            if tag.key not in selected_keys:
                self.available_list.insert("end", tag.display)

    def _available_visible_tags(self) -> list[TagIdentity]:
        selected_keys = {tag.key for tag in self.selected_tags}
        return [tag for tag in self.filtered_tags if tag.key not in selected_keys]

    def _add_selected(self) -> None:
        visible = self._available_visible_tags()
        additions = [visible[index] for index in self.available_list.curselection()]
        if len(self.selected_tags) + len(additions) > MAX_SELECTED_TAGS:
            messagebox.showwarning("Output tags", f"The limit is {MAX_SELECTED_TAGS} output tags.", parent=self)
            return
        existing = {tag.key for tag in self.selected_tags}
        self.selected_tags.extend(tag for tag in additions if tag.key not in existing)
        self._refresh_selected()
        self._refresh_available()
        self._invalidate_results()

    def _remove_selected(self) -> None:
        indexes = set(self.selected_list.curselection())
        self.selected_tags = [tag for index, tag in enumerate(self.selected_tags) if index not in indexes]
        self._refresh_selected()
        self._refresh_available()
        self._invalidate_results()

    def _clear_selected_tags(self) -> None:
        self.selected_tags.clear()
        self._refresh_selected()
        self._refresh_available()
        self._invalidate_results()
        self.status_var.set("Cleared all selected values")

    def _refresh_selected(self) -> None:
        self.selected_list.delete(0, "end")
        for tag in self.selected_tags:
            self.selected_list.insert("end", tag.display)

    def _paste_tag_clipboard(self) -> None:
        try:
            text = self.clipboard_get()
        except tk.TclError:
            messagebox.showwarning("Paste tags", "The clipboard does not contain text.", parent=self)
            return
        self.tag_import_text.delete("1.0", "end")
        self.tag_import_text.insert("1.0", text)
        self._add_imported_tag_text()

    def _clear_tag_import_text(self) -> None:
        self.tag_import_text.delete("1.0", "end")
        self.tag_import_text.focus_set()

    def _handle_tag_drop(self, event):
        self.tag_import_text.delete("1.0", "end")
        self.tag_import_text.insert("1.0", event.data)
        self._add_imported_tag_text()
        return event.action

    def _add_imported_tag_text(self) -> str:
        text = self.tag_import_text.get("1.0", "end-1c")
        if not text.strip():
            messagebox.showwarning("Add tags", "Paste or drag at least one tag identity first.", parent=self)
            return "break"
        result = resolve_tag_import(text, self.tags, self.selected_tags)
        capacity = max(0, MAX_SELECTED_TAGS - len(self.selected_tags))
        additions = list(result.additions[:capacity])
        limited = len(result.additions) - len(additions)
        self.selected_tags.extend(additions)
        if additions:
            self._refresh_selected()
            self._refresh_available()
            self._invalidate_results()
            self.tag_import_text.delete("1.0", "end")

        issues: list[str] = []
        if result.not_found:
            examples = "\n".join(result.not_found[:5])
            issues.append(f"Not found in this source ({len(result.not_found)}):\n{examples}")
        if result.malformed:
            examples = "\n".join(result.malformed[:5])
            issues.append(f"Malformed lines ({len(result.malformed)}):\n{examples}")
        if limited:
            issues.append(f"Skipped at the {MAX_SELECTED_TAGS}-tag selection limit: {limited}")

        summary = f"Added {len(additions)} tag(s)"
        if result.duplicates:
            summary += f"; ignored {len(result.duplicates)} duplicate(s)"
        self.status_var.set(summary)
        if issues:
            messagebox.showwarning("Tag import", summary + "\n\n" + "\n\n".join(issues), parent=self)
        elif not additions and not result.duplicates:
            messagebox.showwarning("Tag import", "No matching tag identities were found.", parent=self)
        return "break"

    def _add_condition(self) -> None:
        remaining = MAX_CONDITIONS - (
            len(self.conditions) + len(self.preprocess_conditions)
        )
        if remaining <= 0:
            messagebox.showwarning(
                "Conditions",
                f"The limit is {MAX_CONDITIONS} conditions.",
                parent=self,
            )
            return
        numeric_tags = [tag for tag in self.tags if tag.numeric]
        if not numeric_tags:
            messagebox.showwarning(
                "Conditions",
                "No numeric live or imported values are available.",
                parent=self,
            )
            return
        dialog = ConditionDialog(
            self,
            numeric_tags,
            preferred_tags=tuple(
                tag for tag in self.selected_tags if tag.numeric
            ),
            max_conditions=remaining,
        )
        self.wait_window(dialog)
        if dialog.result:
            self.conditions.extend(dialog.result)
            self._refresh_conditions()
            self._invalidate_results()

    def _add_preprocess_condition(self) -> None:
        remaining = MAX_CONDITIONS - (
            len(self.conditions) + len(self.preprocess_conditions)
        )
        if remaining <= 0:
            messagebox.showwarning(
                "Conditions",
                f"The limit is {MAX_CONDITIONS} conditions.",
                parent=self,
            )
            return
        numeric_tags = [tag for tag in self.tags if tag.numeric]
        if not numeric_tags:
            messagebox.showwarning(
                "Conditions",
                "No numeric live or imported values are available.",
                parent=self,
            )
            return
        dialog = ConditionDialog(
            self,
            numeric_tags,
            preferred_tags=tuple(
                tag for tag in self.selected_tags if tag.numeric
            ),
            max_conditions=remaining,
        )
        self.wait_window(dialog)
        if not dialog.result:
            return
        lookback_minutes = self._ask_preprocess_lookback(initialvalue=60)
        if lookback_minutes is None:
            return
        self.preprocess_conditions.extend(
            PreprocessCondition(
                condition,
                timedelta(minutes=lookback_minutes),
            )
            for condition in dialog.result
        )
        self._refresh_conditions()
        self._invalidate_results()
        self.status_var.set(
            "Pre-process conditions changed; show matching data to refresh."
        )

    def _ask_preprocess_lookback(
        self,
        *,
        initialvalue: int,
    ) -> int | None:
        return simpledialog.askinteger(
            "Pre-process condition",
            (
                "Keep output points when this condition matched shortly "
                "before them.\n\nPrior lookback window in minutes:"
            ),
            parent=self,
            initialvalue=initialvalue,
            minvalue=1,
            maxvalue=10_080,
        )

    def _selected_condition_reference(
        self,
        event: tk.Event | None = None,
    ) -> tuple[str, int] | None:
        if event is not None:
            item_id = self.condition_tree.identify_row(event.y)
            if not item_id:
                return None
            self.condition_tree.selection_set(item_id)
        else:
            selected = self.condition_tree.selection()
            if not selected:
                return None
            item_id = selected[0]
        kind, separator, index_text = str(item_id).partition(":")
        if not separator or kind not in {"same", "pre"}:
            return None
        try:
            index = int(index_text)
        except ValueError:
            return None
        collection = (
            self.conditions if kind == "same" else self.preprocess_conditions
        )
        if not 0 <= index < len(collection):
            return None
        return kind, index

    def _edit_condition(
        self,
        event: tk.Event | None = None,
    ) -> str | None:
        if self._busy:
            return None
        reference = self._selected_condition_reference(event)
        if reference is None:
            return None
        kind, index = reference
        existing = (
            self.conditions[index]
            if kind == "same"
            else self.preprocess_conditions[index].condition
        )
        dialog_tags: tuple[TagIdentity, ...] = tuple(self.tags)
        if not any(tag.key == existing.identity.key for tag in dialog_tags):
            dialog_tags = (*dialog_tags, existing.identity)
        remaining = MAX_CONDITIONS - (
            len(self.conditions) + len(self.preprocess_conditions)
        ) + 1
        dialog = ConditionDialog(
            self,
            dialog_tags,
            preferred_tags=tuple(
                tag for tag in self.selected_tags if tag.numeric
            ),
            initial=existing.identity,
            initial_conditions=(existing,),
            max_conditions=remaining,
        )
        self.wait_window(dialog)
        if not dialog.result:
            return "break"
        if kind == "same":
            self.conditions[index : index + 1] = dialog.result
        else:
            current = self.preprocess_conditions[index]
            lookback_minutes = self._ask_preprocess_lookback(
                initialvalue=current.lookback_minutes,
            )
            if lookback_minutes is None:
                return "break"
            self.preprocess_conditions[index : index + 1] = [
                PreprocessCondition(
                    condition,
                    timedelta(minutes=lookback_minutes),
                )
                for condition in dialog.result
            ]
        self._refresh_conditions()
        self._invalidate_results()
        return "break"

    def _remove_condition(self) -> None:
        selected = set(self.condition_tree.selection())
        self.conditions = [
            condition
            for index, condition in enumerate(self.conditions)
            if f"same:{index}" not in selected
        ]
        self.preprocess_conditions = [
            condition
            for index, condition in enumerate(self.preprocess_conditions)
            if f"pre:{index}" not in selected
        ]
        self._refresh_conditions()
        self._invalidate_results()

    def _clear_conditions(self) -> None:
        self.conditions.clear()
        self.preprocess_conditions.clear()
        self._refresh_conditions()
        self._invalidate_results()

    def _refresh_conditions(self) -> None:
        self.condition_tree.delete(*self.condition_tree.get_children())
        for index, condition in enumerate(self.conditions):
            self.condition_tree.insert(
                "",
                "end",
                iid=f"same:{index}",
                values=(
                    "Same time",
                    condition.identity.tag,
                    condition.operator,
                    f"{condition.value:g}",
                    "-",
                ),
            )

        for index, item in enumerate(self.preprocess_conditions):
            condition = item.condition
            self.condition_tree.insert(
                "",
                "end",
                iid=f"pre:{index}",
                values=(
                    "Pre-process",
                    condition.identity.tag,
                    condition.operator,
                    f"{condition.value:g}",
                    f"{item.lookback_minutes} min",
                ),
            )

    def _condition_match_mode(self) -> str:
        value = self.condition_match_mode_var.get()
        return normalize_condition_match_mode(
            CONDITION_MATCH_MODES_BY_LABEL.get(value, value)
        )

    def _condition_match_mode_changed(self, _event=None) -> None:
        self._invalidate_results()
        mode_label = self.condition_match_mode_var.get()
        self.status_var.set(
            f"Same-time condition logic set to {mode_label}; "
            "run the query to refresh charts and exports."
        )

    def _invalidate_results(self) -> None:
        self._close_plot()
        self.last_request = None
        self.last_summary = None
        self.preview_rows = ()
        self.preprocessed_rows = ()
        self.chart_rows = ()
        self.condition_matching_ranges = ()
        self.u_value_rows = ()
        self.plot_tags = ()
        self.excel_plot_tags = ()
        self.plot_button.configure(state="disabled")
        self.export_button.configure(state="disabled")

    def _request(self) -> QueryRequest:
        return QueryRequest(
            selected_tags=tuple(self.selected_tags),
            conditions=tuple(self.conditions),
            start=parse_datetime(self.start_var.get()),
            end=parse_datetime(self.end_var.get(), end_of_day=True),
            sample_seconds=trend_interval_seconds(
                self.trend_interval_var.get()
            ),
            condition_match_mode=self._condition_match_mode(),
        )

    def _trend_interval_changed(self) -> None:
        self._invalidate_results()
        self.status_var.set(
            f"Data interval set to {self.trend_interval_var.get()}; "
            "run the query to refresh charts and exports."
        )

    def _edit_formulas(self) -> None:
        numeric_tags = [tag for tag in self.selected_tags if tag.numeric]
        numeric_tags.extend(configured_u_identities(self.u_value_equipment_ids))
        numeric_tags.extend(formula.identity for formula in self.formulas)
        dialog = FormulaDialog(self, numeric_tags, self.formulas)
        self.wait_window(dialog)
        if dialog.result is None:
            return
        self.formulas = dialog.result
        self._refresh_formula_button()
        valid_keys = {formula.identity.key for formula in self.formulas}
        self.series_styles = {
            key: style
            for key, style in self.series_styles.items()
            if key[0] != "CALCULATED" or key in valid_keys
        }
        for formula in self.formulas:
            self.series_styles.setdefault(
                formula.identity.key,
                normalize_plot_style(formula.plot_style),
            )
        self._invalidate_results()
        self.status_var.set(
            f"Saved {len(self.formulas):,} calculated value(s); run the query to update them"
        )

    def _refresh_formula_button(self) -> None:
        count = len(self.formulas)
        self.formula_button.configure(
            text=(
                f"Calculated values… ({count})"
                if count
                else "Calculated values…"
            )
        )

    def _select_configured_u_values(self) -> None:
        dialog = ConfiguredUValueDialog(self, self.u_value_equipment_ids)
        self.wait_window(dialog)
        if dialog.result is None:
            return
        self.u_value_equipment_ids = dialog.result
        self._refresh_u_value_button()
        self._invalidate_results()
        count = len(self.u_value_equipment_ids)
        self.status_var.set(
            f"Selected {count} configured U-value trend{'s' if count != 1 else ''}; "
            "run the query to visualize them."
            if count
            else "Cleared configured U-value trends."
        )

    def _refresh_u_value_button(self) -> None:
        count = len(self.u_value_equipment_ids)
        self.u_value_button.configure(
            text=(
                f"Configured U-values… ({count})"
                if count
                else "Configured U-values…"
            )
        )

    def _run_query(self) -> None:
        try:
            request = self._request()
            if not request.selected_tags and not self.u_value_equipment_ids:
                raise ValueError("Select at least one value or configured U-value.")
            if request.selected_tags:
                self.repository._validate(request)
            formula_definitions = validate_formula_definitions(
                self.formulas,
                (
                    *tuple(tag for tag in self.selected_tags if tag.numeric),
                    *configured_u_identities(self.u_value_equipment_ids),
                ),
            )
        except Exception as exc:
            messagebox.showwarning("Query", str(exc), parent=self)
            return
        self.formulas = list(formula_definitions)
        self._cancel_requested = False
        self.repository.begin_operation()
        repository = self.repository
        preprocess_conditions = tuple(self.preprocess_conditions)

        def query():
            u_value_inputs = configured_u_input_identities(
                self.u_value_equipment_ids
            )
            preload_identities: dict[tuple[str, str, str], TagIdentity] = {
                identity.key: identity
                for identity in (*request.selected_tags, *u_value_inputs)
            }
            for condition in request.conditions:
                preload_identities.setdefault(
                    condition.identity.key,
                    condition.identity,
                )
            preload_start = request.start
            if preprocess_conditions:
                preload_start -= max(
                    item.lookback for item in preprocess_conditions
                )
                for item in preprocess_conditions:
                    preload_identities.setdefault(
                        item.condition.identity.key,
                        item.condition.identity,
                    )
            if preload_identities and len(preload_identities) <= MAX_SELECTED_TAGS:
                preload = getattr(repository, "preload", None)
                if callable(preload):
                    self._post_background_status(
                        "Reading the bounded historian values…"
                    )
                    preload(
                        QueryRequest(
                            selected_tags=tuple(preload_identities.values()),
                            conditions=(),
                            start=preload_start,
                            end=request.end,
                            sample_seconds=request.sample_seconds,
                        ),
                        progress_callback=lambda block, total: (
                            self._post_background_status(
                                f"Reading historian block {block} of {total}…"
                            )
                        ),
                    )
            u_value_rows = read_configured_u_rows(
                repository,
                self.u_value_equipment_ids,
                start=request.start,
                end=request.end,
                conditions=request.conditions,
                sample_seconds=request.sample_seconds,
                condition_match_mode=request.condition_match_mode,
            )
            if preprocess_conditions:
                if request.selected_tags:
                    unfiltered_summary = repository.summarize(request)
                    if unfiltered_summary.result_rows > MAX_FORMULA_INPUT_VALUES:
                        raise ValueError(
                            "Pre-process filtering needs "
                            f"{unfiltered_summary.result_rows:,} source values. "
                            "Narrow the date range or selected values to "
                            f"{MAX_FORMULA_INPUT_VALUES:,} values or fewer."
                        )
                    source_rows = _read_all_rows(repository, request)
                else:
                    unfiltered_summary = QuerySummary(0, 0)
                    source_rows = ()
                trigger_identities = tuple(
                    dict.fromkeys(
                        item.condition.identity
                        for item in preprocess_conditions
                    )
                )
                trigger_request = QueryRequest(
                    selected_tags=trigger_identities,
                    conditions=(),
                    start=preload_start,
                    end=request.end,
                    sample_seconds=request.sample_seconds,
                )
                trigger_rows = _read_all_rows(repository, trigger_request)
                combined_rows = (*source_rows, *u_value_rows)
                if len(combined_rows) + len(trigger_rows) > MAX_FORMULA_INPUT_VALUES:
                    raise ValueError(
                        "The output and pre-process trigger reads contain "
                        f"{len(combined_rows) + len(trigger_rows):,} values. "
                        "Narrow the date range, selected values, or lookback to "
                        f"{MAX_FORMULA_INPUT_VALUES:,} values or fewer."
                    )
                filtered_rows = filter_rows_by_preprocess_conditions(
                    combined_rows,
                    trigger_rows,
                    preprocess_conditions,
                )
                selected_keys = {tag.key for tag in request.selected_tags}
                u_value_keys = {
                    tag.key
                    for tag in configured_u_identities(
                        self.u_value_equipment_ids
                    )
                }
                filtered_source_rows = tuple(
                    row
                    for row in filtered_rows
                    if (str(row[6]), str(row[7]), str(row[1]))
                    in selected_keys
                )
                u_value_rows = tuple(
                    row
                    for row in filtered_rows
                    if (str(row[6]), str(row[7]), str(row[1]))
                    in u_value_keys
                )
                summary = QuerySummary(
                    result_rows=len(filtered_source_rows),
                    matching_timestamps=len(
                        {
                            row[0]
                            for row in filtered_source_rows
                            if row and isinstance(row[0], datetime)
                        }
                    ),
                )
                preview = filtered_source_rows[:PREVIEW_ROW_LIMIT]
                numeric_chart_rows = downsample_rows(
                    filtered_source_rows,
                    request.selected_tags,
                    maximum_points_per_series=MAX_CHART_POINTS_PER_SERIES,
                )
                numeric_keys = {
                    identity.key
                    for identity in request.selected_tags
                    if identity.numeric
                }
                text_chart_rows = tuple(
                    row
                    for row in filtered_source_rows
                    if (str(row[6]), str(row[7]), str(row[1]))
                    not in numeric_keys
                )
                chart_rows = tuple(
                    sorted(
                        (*numeric_chart_rows, *text_chart_rows),
                        key=lambda row: (
                            row[0],
                            str(row[1]),
                            str(row[6]),
                            str(row[7]),
                        ),
                    )
                )
                condition_matching_ranges = _matching_ranges_from_rows(
                    tuple(filtered_rows),
                    request.sample_seconds,
                )
                formula_rows = downsample_rows(
                    calculate_formula_rows(
                        formula_definitions,
                        (*filtered_source_rows, *u_value_rows),
                    ),
                    tuple(
                        definition.identity
                        for definition in formula_definitions
                    ),
                    maximum_points_per_series=MAX_CHART_POINTS_PER_SERIES,
                )
                preprocess_detail = (
                    unfiltered_summary.result_rows + len(combined_rows) - len(source_rows),
                    len(filtered_rows),
                    len(preprocess_conditions),
                )
                preprocessed_rows = filtered_source_rows
            else:
                if request.selected_tags:
                    self._post_background_status(
                        "Matching conditions and summarizing results…"
                    )
                    summary = repository.summarize(request)
                    preview = repository.preview(request, PREVIEW_ROW_LIMIT)
                    self._post_background_status(
                        "Preparing the bounded chart preview…"
                    )
                    chart_rows = repository.chart_rows(request)
                else:
                    summary = QuerySummary(result_rows=0, matching_timestamps=0)
                    preview = []
                    chart_rows = []
                condition_matching_ranges = repository.condition_matching_ranges(
                    request
                )
                formula_rows = _formula_preview_rows(
                    repository,
                    request,
                    formula_definitions,
                    tuple(tuple(row) for row in u_value_rows),
                    source_result_rows=summary.result_rows,
                )
                preprocess_detail = None
                preprocessed_rows = ()
            return (
                request,
                summary,
                preview,
                chart_rows,
                u_value_rows,
                formula_rows,
                condition_matching_ranges,
                preprocessed_rows,
                preprocess_detail,
            )

        action = (
            "Reading live IP.21 and matching conditions…"
            if repository.is_live
            else f"Reading {repository.source.label} and matching conditions…"
        )
        self._background(
            action,
            query,
            self._query_complete,
            cancelable=True,
        )

    def _query_complete(self, result) -> None:
        self._cancel_requested = False
        self._close_plot()
        request, summary, rows, chart_rows, u_value_rows = result[:5]
        self.last_request = request
        self.last_summary = summary
        self.preview_rows = tuple(tuple(row) for row in rows)
        self.preprocessed_rows = (
            tuple(tuple(row) for row in result[7])
            if len(result) > 7
            else ()
        )
        self.chart_rows = tuple(tuple(row) for row in chart_rows)
        self.condition_matching_ranges = (
            tuple(result[6]) if len(result) > 6 else ()
        )
        self.u_value_rows = tuple(tuple(row) for row in u_value_rows)
        formula_rows = (
            tuple(tuple(row) for row in result[5])
            if len(result) > 5
            else calculate_formula_rows(
                self.formulas,
                (*self.chart_rows, *u_value_rows),
            )
        )
        self.calculated_rows = (*self.u_value_rows, *formula_rows)
        calculated_tags = tuple(formula.identity for formula in self.formulas)
        u_value_tags = configured_u_identities(self.u_value_equipment_ids)
        self.plot_tags, _omitted = limit_plot_tags(
            (*request.selected_tags, *u_value_tags, *calculated_tags)
        )
        self.excel_plot_tags = tuple(
            tag
            for tag in (*request.selected_tags, *u_value_tags, *calculated_tags)
            if tag.numeric
        )
        self.result_tree.delete(*self.result_tree.get_children())
        for row in rows:
            display_row = list(row)
            if isinstance(display_row[0], datetime):
                display_row[0] = display_row[0].strftime("%Y-%m-%d %H:%M:%S")
            if len(display_row) > 8 and isinstance(display_row[8], datetime):
                display_row[8] = display_row[8].strftime("%Y-%m-%d %H:%M:%S")
            self.result_tree.insert("", "end", values=display_row)
        clipped = " (preview limited)" if summary.result_rows > PREVIEW_ROW_LIMIT else ""
        preprocess_detail = result[8] if len(result) > 8 else None
        preprocess_status = ""
        if preprocess_detail is not None:
            before_count, after_count, condition_count = preprocess_detail
            preprocess_status = (
                f"; {condition_count:,} pre-process condition(s) kept "
                f"{after_count:,} of {before_count:,} output values"
            )
        self._set_busy(
            False,
            f"Found {summary.result_rows:,} source values and calculated "
            f"{len(u_value_rows):,} U-value points at "
            f"{trend_interval_label(request.sample_seconds)} intervals"
            f"{clipped}{preprocess_status}",
        )
        if self._open_plot_after_id is not None:
            self.after_cancel(self._open_plot_after_id)
        self._open_plot_after_id = self.after_idle(self._open_plot_from_idle)

    def _open_plot_from_idle(self) -> None:
        self._open_plot_after_id = None
        self._open_plot()

    def _set_plot_tags(self, tags: tuple[TagIdentity, ...]) -> None:
        self.plot_tags = tags

    def _set_plot_chart_mode(self, mode: str) -> None:
        self.plot_chart_mode = mode

    def _set_python_plot_options(self, options: PythonPlotOptions) -> None:
        self.plot_options = options

    def _set_excel_plot_tags(self, tags: tuple[TagIdentity, ...]) -> None:
        self.excel_plot_tags = tags

    def _set_excel_plot_options(self, options: ExcelPlotOptions) -> None:
        self.excel_plot_options = options

    def _set_series_styles(
        self,
        styles: dict[tuple[str, str, str], str],
    ) -> None:
        self.series_styles.update(
            {key: normalize_plot_style(value) for key, value in styles.items()}
        )

    def _close_plot(self) -> None:
        if self.plot_window is not None:
            try:
                if self.plot_window.winfo_exists():
                    self.plot_window.destroy()
            except tk.TclError:
                pass
        self.plot_window = None

    def _open_plot(self) -> None:
        if not self.last_request or not (self.chart_rows or self.calculated_rows):
            return
        if self.plot_window is not None and self.plot_window.winfo_exists():
            self.plot_window.deiconify()
            self.plot_window.lift()
            self.plot_window.focus_force()
            return
        try:
            self.plot_window = PlotDialog(
                self,
                rows=(*self.chart_rows, *self.calculated_rows),
                tags=(
                    *self.last_request.selected_tags,
                    *configured_u_identities(self.u_value_equipment_ids),
                    *(formula.identity for formula in self.formulas),
                ),
                selected_tags=self.plot_tags,
                chart_mode=self.plot_chart_mode,
                on_selection_changed=self._set_plot_tags,
                on_mode_changed=self._set_plot_chart_mode,
                python_options=self.plot_options,
                excel_selected_tags=self.excel_plot_tags,
                excel_options=self.excel_plot_options,
                on_python_options_changed=self._set_python_plot_options,
                on_excel_selection_changed=self._set_excel_plot_tags,
                on_excel_options_changed=self._set_excel_plot_options,
                on_excel_export=lambda: self._export(plot_updates_applied=True),
                series_styles=self.series_styles,
                on_series_styles_changed=self._set_series_styles,
                range_start=self.last_request.start,
                range_end=self.last_request.end,
                condition_ranges=self.condition_matching_ranges,
            )
        except Exception as exc:
            self.plot_window = None
            messagebox.showerror("LENZ plot", str(exc), parent=self)

    def _export(self, *, plot_updates_applied: bool = False) -> None:
        if self._busy:
            return
        if not self.last_request or not self.last_summary:
            return
        if self.plot_window is not None and not plot_updates_applied:
            try:
                if self.plot_window.winfo_exists():
                    self.plot_window.apply_pending_updates()
            except tk.TclError:
                self.plot_window = None
        export_rows = self.last_summary.result_rows + len(self.u_value_rows)
        if export_rows > MAX_EXCEL_EXPORT_ROWS:
            messagebox.showwarning(
                "Excel export",
                f"The result has {export_rows:,} rows. Narrow it to "
                f"{MAX_EXCEL_EXPORT_ROWS:,} rows or fewer.",
                parent=self,
            )
            return
        if self.last_summary.matching_timestamps > EXCEL_DATA_ROWS_PER_SHEET:
            messagebox.showwarning(
                "Excel export",
                "The result has "
                f"{self.last_summary.matching_timestamps:,} matching timestamps. "
                "Narrow it to "
                f"{EXCEL_DATA_ROWS_PER_SHEET:,} timestamps or fewer for Excel's "
                "Wide Data sheet.",
                parent=self,
            )
            return
        destination = filedialog.asksaveasfilename(
            parent=self,
            title="Export LENZ results",
            defaultextension=".xlsx",
            filetypes=[("Excel workbook", "*.xlsx")],
            initialfile=f"LENZ_{datetime.now():%Y%m%d_%H%M%S}.xlsx",
        )
        if not destination:
            return
        request = self.last_request
        summary = self.last_summary
        repository = self.repository

        def progress(rows: int) -> None:
            self.after(
                0,
                lambda: self.status_var.set(
                    f"Exporting Excel… {rows:,} of {export_rows:,} rows"
                ),
            )

        def export():
            return export_to_excel(
                repository,
                request,
                summary,
                Path(destination),
                progress,
                plot_tags=self.excel_plot_tags,
                plot_chart_mode=(
                    "combined"
                    if self.excel_plot_options.layout == "paired"
                    else "separate"
                ),
                excel_options=self.excel_plot_options,
                formula_definitions=self.formulas,
                additional_tags=configured_u_identities(
                    self.u_value_equipment_ids
                ),
                additional_rows=self.u_value_rows,
                base_rows=(
                    self.preprocessed_rows
                    if self.preprocess_conditions
                    else None
                ),
                series_styles=self.series_styles,
            )

        self._background("Exporting Excel workbook…", export, lambda rows: self._export_complete(destination, rows))

    def _export_complete(self, destination: str, rows: int) -> None:
        self._set_busy(False, f"Exported {rows:,} rows to {destination}")
        messagebox.showinfo("LENZ", f"Excel export complete:\n{destination}", parent=self)

    def destroy(self) -> None:
        if self._open_plot_after_id is not None:
            try:
                self.after_cancel(self._open_plot_after_id)
            except tk.TclError:
                pass
            self._open_plot_after_id = None
        super().destroy()


def main() -> None:
    from lenz.synthetic_data import ensure_default_demo

    ensure_default_demo(SOURCES["live"])
    app = LENZApp()
    app.mainloop()


if __name__ == "__main__":
    main()
