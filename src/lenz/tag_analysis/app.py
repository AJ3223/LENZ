from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
import math
from pathlib import Path
import threading
import traceback
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Callable, Sequence

from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.dates import AutoDateLocator, ConciseDateFormatter, date2num
from matplotlib.figure import Figure

from lenz.app import (
    APP_BASE,
    DND_TEXT,
    DRAG_DROP_AVAILABLE,
    ConditionDialog,
    DateTimeDialog,
    load_source_data,
    parse_datetime,
)
from lenz.chart_interaction import HOVER_HELP, MatplotlibValueInspector
from lenz.config import (
    EXCEL_DATA_ROWS_PER_SHEET,
    FETCH_BATCH_SIZE,
    MAX_EXCEL_EXPORT_ROWS,
    MAX_CONDITIONS,
    SOURCES,
    SourceSpec,
)
from lenz.database import HistorianRepository
from lenz.exporter import export_to_excel
from lenz.formula_ui import FormulaDialog
from lenz.formulas import (
    FormulaDefinition,
    PLOT_STYLE_LINE,
    PLOT_STYLE_VERTICAL,
    SeriesStyle,
    calculate_formula_rows,
    normalize_plot_style,
    validate_formula_definitions,
)
from lenz.models import (
    Condition,
    QueryRequest,
    QuerySummary,
    TagIdentity,
    TransientImport,
    historian_map_is_discrete,
)
from lenz.plotting import (
    CHART_MODE_SEPARATE,
    ExcelPlotOptions,
    PlotDialog,
    PythonPlotOptions,
)
from lenz.tag_input import resolve_tag_import
from lenz.trend_controls import (
    DEFAULT_TREND_INTERVAL_SECONDS,
    build_trend_interval_selector,
    trend_interval_label,
    trend_interval_seconds,
)
from lenz.ui_layout import (
    NO_SAVED_CONFIG_LABEL,
    ScrollablePage,
    apply_lenz_windows_identity,
    build_workspace_header,
    build_workspace_view_tabs,
    configure_lenz_theme,
    is_no_saved_config,
    saved_config_selector_values,
    set_preferred_window_size,
    style_lenz_listbox,
)
from lenz.u_value.series import (
    calculate_configured_u_rows,
    configured_u_identities,
    configured_u_input_identities,
)
from lenz.u_value.series_ui import ConfiguredUValueDialog
from .analysis import (
    AnalysisMarker,
    PreprocessCondition,
    calculate_metrics_from_series,
    downsample_rows,
    filter_rows_by_preprocess_conditions,
    minmax_downsample,
    numeric_series,
    rolling_average,
    slider_position_to_time,
    split_discontinuous_points,
)
from .config import (
    MAX_ANALYSIS_TAGS,
    SAVED_TAG_ANALYSIS_DIR,
    SeriesVisibility,
    TagAnalysisConfig,
    config_path_for_name,
    list_tag_analysis_configs,
    load_tag_analysis_config,
    resolve_config_identities,
    save_tag_analysis_config,
)


MAX_ANALYSIS_VALUES = 1_000_000
SLIDER_MAXIMUM = 1000.0
CHART_POINTS_PER_SERIES = 3500
MARKER_COLORS = (
    "#D97706",
    "#7C3AED",
    "#DC2626",
    "#0891B2",
    "#4D7C0F",
    "#B45309",
)


def _fmt_number(value: float | None) -> str:
    if value is None or not math.isfinite(value):
        return "-"
    magnitude = abs(value)
    if magnitude != 0 and (magnitude >= 1_000_000 or magnitude < 0.001):
        return f"{value:.4e}"
    return f"{value:,.4f}".rstrip("0").rstrip(".")


def _fmt_duration(value: timedelta | None) -> str:
    if value is None:
        return "-"
    seconds = max(0, int(round(value.total_seconds())))
    days, seconds = divmod(seconds, 86_400)
    hours, seconds = divmod(seconds, 3_600)
    minutes, seconds = divmod(seconds, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {seconds}s"
    return f"{seconds}s"


def _read_analysis_rows(
    repository: HistorianRepository,
    request: QueryRequest,
    summary: QuerySummary,
) -> tuple[tuple[object, ...], ...]:
    if summary.result_rows > MAX_ANALYSIS_VALUES:
        raise ValueError(
            f"The result contains {summary.result_rows:,} values. Narrow the date "
            f"range or tag selection to {MAX_ANALYSIS_VALUES:,} values or fewer "
            "for interactive slider calculations."
        )
    rows: list[tuple[object, ...]] = []
    with repository.stream(request) as cursor:
        while batch := cursor.fetchmany(FETCH_BATCH_SIZE):
            rows.extend(tuple(row) for row in batch)
            if len(rows) > MAX_ANALYSIS_VALUES:
                raise ValueError(
                    f"The interactive analysis limit is {MAX_ANALYSIS_VALUES:,} values."
                )
    return tuple(rows)


class _TagAnalysisMixin:
    def _initialize_tag_analysis(
        self,
        *,
        on_explore: Callable[[TagAnalysisConfig], None] | None = None,
        initial_config: TagAnalysisConfig | None = None,
        source: SourceSpec | None = None,
        imports: Sequence[TransientImport] = (),
    ) -> None:
        self.repository = HistorianRepository(source or SOURCES["live"])
        self.workspace_imports: tuple[TransientImport, ...] = tuple(imports)
        self.repository.set_imports(self.workspace_imports)
        self.live_tags: list[TagIdentity] = []
        self.tags: list[TagIdentity] = [
            tag
            for item in self.workspace_imports
            for tag in item.tags
            if tag.numeric
        ]
        self.filtered_tags: list[TagIdentity] = []
        self.selected_tags: list[TagIdentity] = []
        self.conditions: list[Condition] = []
        self.preprocess_conditions: list[PreprocessCondition] = []
        self.u_value_equipment_ids: list[str] = []
        self.formulas: list[FormulaDefinition] = []
        self.markers: list[AnalysisMarker] = []
        self.reference_marker_index: int | None = None
        self.trend_interval_var = tk.StringVar(
            value=trend_interval_label(DEFAULT_TREND_INTERVAL_SECONDS)
        )

        self.last_request: QueryRequest | None = None
        self.last_summary: QuerySummary | None = None
        self.raw_rows: tuple[tuple[object, ...], ...] = ()
        self.analysis_rows: tuple[tuple[object, ...], ...] = ()
        self.display_rows: tuple[tuple[object, ...], ...] = ()
        self.chart_identities: tuple[TagIdentity, ...] = ()
        self.series_cache: dict[
            tuple[str, str, str],
            list[tuple[datetime, float]],
        ] = {}

        self.custom_plot_window: PlotDialog | None = None
        self.custom_plot_tags: tuple[TagIdentity, ...] = ()
        self.custom_plot_mode = CHART_MODE_SEPARATE
        self.custom_plot_options = PythonPlotOptions(
            title="Tag analysis over time",
        )
        self.custom_excel_tags: tuple[TagIdentity, ...] = ()
        self.custom_excel_options = ExcelPlotOptions()
        self.series_styles: dict[tuple[str, str, str], str] = {}
        self.chart_visibility_vars: dict[str, tk.BooleanVar] = {}
        self.saved_chart_visibility: dict[str, bool] = {}
        self.show_chart_legends_var = tk.BooleanVar(value=True)
        self.series_visibility_vars: dict[
            tuple[str, str, str],
            tk.BooleanVar,
        ] = {}
        self.saved_series_visibility: dict[
            tuple[str, str, str],
            bool,
        ] = {}
        self.saved_config_paths: dict[str, Path] = {}
        self.active_config_path: Path | None = None

        self._busy = False
        self._filter_after_id: str | None = None
        self._recalculate_after_id: str | None = None
        self._chart_xlim_after_id: str | None = None
        self._pending_chart_xlim: tuple[float, float] | None = None
        self._syncing_chart_window = False
        self._chart_xlim_callbacks: list[tuple[object, int]] = []
        self._page_wheel_bindings: list[tuple[str, str]] = []
        self._on_explore_callback = on_explore
        self._pending_workspace_config = initial_config
        self._workspace_entry_loaded = False
        self._shutdown_complete = False
        self._load_source_after_id: str | None = None
        self._configure_styles()
        self._build_ui()
        self._refresh_saved_configs()
        self._load_source_after_id = self.after(
            100,
            self._run_initial_source_load,
        )

    def _dialog_parent(self) -> tk.Misc:
        return self.winfo_toplevel()

    def _run_initial_source_load(self) -> None:
        self._load_source_after_id = None
        self._load_source()

    def _configure_styles(self) -> None:
        configure_lenz_theme(self)

    def _build_ui(self) -> None:
        self.shell = ttk.Frame(self)
        self.shell.pack(fill="both", expand=True)
        header, _action = build_workspace_header(
            self.shell,
            title="Event Analysis",
            subtitle=(
                "Use the current Explore study to compare behavior before and "
                "after an event, adjust the window live, and inspect trend and "
                "data-quality metrics."
            ),
        )
        header.pack(fill="x", padx=14, pady=(12, 0))
        (
            workspace_tabs,
            self.workspace_view_var,
            self.explore_nav_button,
            self.event_analysis_nav_button,
        ) = build_workspace_view_tabs(
            self.shell,
            active="event-analysis",
            on_explore=self._open_explore_workspace,
            on_event_analysis=lambda: None,
        )
        workspace_tabs.pack(fill="x", padx=14, pady=(4, 8))
        self.notebook = ttk.Notebook(self.shell)
        self.notebook.pack(fill="both", expand=True)
        self.setup_tab = ttk.Frame(self.notebook)
        self.analysis_tab = ttk.Frame(self.notebook)
        self.notebook.add(self.setup_tab, text="Tag Setup")
        self.notebook.add(self.analysis_tab, text="Analysis")

        self.setup_page = ScrollablePage(
            self.setup_tab,
            padding=14,
            minimum_content_width=1040,
        )
        self.setup_page.pack(fill="both", expand=True)
        self.analysis_page = ScrollablePage(
            self.analysis_tab,
            padding=14,
            minimum_content_width=1040,
        )
        self.analysis_page.pack(fill="both", expand=True)
        self._bind_active_page_scrolling()
        # Kept as a compatibility alias for existing integrations that scroll
        # the original single page.
        self.page = self.setup_page
        root = self.setup_page.content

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
        self.saved_config_combo.grid(
            row=0,
            column=0,
            sticky="ew",
            padx=(0, 8),
        )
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
        self.delete_config_button = ttk.Button(
            saved_frame,
            text="Delete",
            command=self._delete_saved_config,
            style="PL.Danger.TButton",
        )
        self.delete_config_button.grid(row=0, column=4)
        ttk.Label(
            saved_frame,
            text=(
                "Saves dates, tags, conditions, calculated tags, event points, "
                "rolling-average settings, and chart choices. Historian results "
                "are read fresh when you run the analysis."
            ),
            style="Sub.TLabel",
            wraplength=900,
        ).grid(
            row=1,
            column=0,
            columnspan=5,
            sticky="w",
            pady=(6, 0),
        )

        range_frame = ttk.LabelFrame(
            root,
            text="1. Historian range",
            padding=9,
        )
        range_frame.pack(fill="x")
        range_frame.columnconfigure(0, weight=1)
        range_frame.columnconfigure(1, weight=1)
        ttk.Label(range_frame, text="Start").grid(row=0, column=0, sticky="w")
        ttk.Label(range_frame, text="End").grid(row=0, column=1, sticky="w")
        self.start_var = tk.StringVar()
        self.end_var = tk.StringVar()
        start_controls = ttk.Frame(range_frame)
        start_controls.grid(row=1, column=0, sticky="ew", padx=(0, 8))
        start_controls.columnconfigure(0, weight=1)
        self.start_entry = ttk.Entry(start_controls, textvariable=self.start_var)
        self.start_entry.grid(row=0, column=0, sticky="ew")
        self.start_picker_button = ttk.Button(
            start_controls,
            text="Pick…",
            command=lambda: self._pick_datetime(
                self.start_var,
                "Choose historian start",
            ),
        )
        self.start_picker_button.grid(row=0, column=1, padx=(6, 0))
        end_controls = ttk.Frame(range_frame)
        end_controls.grid(row=1, column=1, sticky="ew")
        end_controls.columnconfigure(0, weight=1)
        self.end_entry = ttk.Entry(end_controls, textvariable=self.end_var)
        self.end_entry.grid(row=0, column=0, sticky="ew")
        self.end_picker_button = ttk.Button(
            end_controls,
            text="Pick…",
            command=lambda: self._pick_datetime(
                self.end_var,
                "Choose historian end",
            ),
        )
        self.end_picker_button.grid(row=0, column=1, padx=(6, 0))
        interval_controls = ttk.Frame(range_frame)
        interval_controls.grid(
            row=2,
            column=0,
            columnspan=2,
            sticky="w",
            pady=(6, 0),
        )
        self.trend_interval_combo = build_trend_interval_selector(
            interval_controls,
            self.trend_interval_var,
            self._inputs_changed,
        )
        ttk.Label(
            interval_controls,
            text=(
                "Choose a preset or type a value such as 10 minutes. "
                "Shared by the trend, calculations, custom charts, and export."
            ),
            style="Sub.TLabel",
        ).pack(side="left", padx=(8, 0))
        self.coverage_var = tk.StringVar(value="Loading searchable historian tags…")
        ttk.Label(
            range_frame,
            textvariable=self.coverage_var,
            style="Sub.TLabel",
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.start_var.trace_add("write", self._inputs_changed)
        self.end_var.trace_add("write", self._inputs_changed)

        selection = ttk.Frame(root)
        selection.pack(fill="both", expand=True, pady=(9, 0))
        selection.columnconfigure(0, weight=3)
        selection.columnconfigure(1, weight=2)
        selection.rowconfigure(0, weight=1)

        tags_frame = ttk.LabelFrame(
            selection,
            text=f"2. Tags to analyze (up to {MAX_ANALYSIS_TAGS})",
            padding=9,
        )
        tags_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        tags_frame.columnconfigure(0, weight=1)
        tags_frame.columnconfigure(2, weight=1)
        tags_frame.rowconfigure(2, weight=1)
        ttk.Label(tags_frame, text="Search tags").grid(row=0, column=0, sticky="w")
        ttk.Label(tags_frame, text="Selected tags").grid(
            row=0,
            column=2,
            sticky="w",
        )
        self.tag_filter_var = tk.StringVar()
        self.tag_filter_var.trace_add("write", self._schedule_filter)
        self.tag_filter_entry = ttk.Entry(
            tags_frame,
            textvariable=self.tag_filter_var,
        )
        self.tag_filter_entry.grid(row=1, column=0, sticky="ew", pady=(3, 5))

        available_shell = ttk.Frame(tags_frame)
        available_shell.grid(row=2, column=0, sticky="nsew")
        self.available_list = tk.Listbox(
            available_shell,
            selectmode="extended",
            exportselection=False,
            height=10,
        )
        style_lenz_listbox(self.available_list)
        available_scroll = ttk.Scrollbar(
            available_shell,
            command=self.available_list.yview,
        )
        self.available_list.configure(yscrollcommand=available_scroll.set)
        self.available_list.pack(side="left", fill="both", expand=True)
        available_scroll.pack(side="right", fill="y")
        self.available_list.bind(
            "<Double-Button-1>",
            lambda _event: self._add_selected(),
        )

        move_buttons = ttk.Frame(tags_frame)
        move_buttons.grid(row=2, column=1, padx=7)
        self.add_tag_button = ttk.Button(
            move_buttons,
            text="Add →",
            command=self._add_selected,
        )
        self.add_tag_button.pack(pady=3)
        self.remove_tag_button = ttk.Button(
            move_buttons,
            text="← Remove",
            command=self._remove_selected,
        )
        self.remove_tag_button.pack(pady=3)
        self.clear_tags_button = ttk.Button(
            move_buttons,
            text="Clear",
            command=self._clear_selected,
        )
        self.clear_tags_button.pack(pady=(10, 3))

        selected_shell = ttk.Frame(tags_frame)
        selected_shell.grid(row=2, column=2, sticky="nsew")
        self.selected_list = tk.Listbox(
            selected_shell,
            selectmode="extended",
            exportselection=False,
            height=10,
        )
        style_lenz_listbox(self.selected_list)
        selected_scroll = ttk.Scrollbar(
            selected_shell,
            command=self.selected_list.yview,
        )
        self.selected_list.configure(yscrollcommand=selected_scroll.set)
        self.selected_list.pack(side="left", fill="both", expand=True)
        selected_scroll.pack(side="right", fill="y")
        self.selected_list.bind(
            "<Double-Button-1>",
            lambda _event: self._remove_selected(),
        )

        drop_frame = ttk.LabelFrame(
            tags_frame,
            text="Drag or paste exact tag identities",
            padding=6,
        )
        drop_frame.grid(
            row=3,
            column=0,
            columnspan=3,
            sticky="ew",
            pady=(7, 0),
        )
        drop_frame.columnconfigure(0, weight=1)
        self.tag_drop_text = tk.Text(
            drop_frame,
            height=2,
            wrap="none",
            undo=True,
        )
        self.tag_drop_text.grid(row=0, column=0, sticky="ew")
        self.paste_tags_button = ttk.Button(
            drop_frame,
            text="Paste",
            command=self._paste_tags,
        )
        self.paste_tags_button.grid(row=0, column=1, padx=(6, 4))
        self.import_tags_button = ttk.Button(
            drop_frame,
            text="Add tags",
            command=self._add_dropped_tags,
        )
        self.import_tags_button.grid(row=0, column=2)
        if DRAG_DROP_AVAILABLE:
            self.tag_drop_text.drop_target_register(DND_TEXT)
            self.tag_drop_text.dnd_bind("<<Drop>>", self._handle_tag_drop)

        rules_frame = ttk.LabelFrame(
            selection,
            text="3. Conditions and tag math",
            padding=9,
        )
        rules_frame.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
        rules_frame.columnconfigure(0, weight=1)
        rules_frame.rowconfigure(1, weight=1)
        ttk.Label(
            rules_frame,
            text=(
                "Same-time rules apply at the output timestamp. Pre-process "
                "rules qualify points shortly after an earlier match. "
                "Double-click a row to edit it."
            ),
            style="Sub.TLabel",
            wraplength=340,
        ).grid(row=0, column=0, sticky="w", pady=(0, 5))
        condition_shell = ttk.Frame(rules_frame)
        condition_shell.grid(row=1, column=0, sticky="nsew")
        condition_shell.columnconfigure(0, weight=1)
        condition_shell.rowconfigure(0, weight=1)
        self.condition_tree = ttk.Treeview(
            condition_shell,
            columns=("type", "tag", "operator", "value", "window"),
            show="headings",
            height=7,
        )
        for column, label, width in (
            ("type", "Type", 70),
            ("tag", "Condition tag", 105),
            ("operator", "Op", 35),
            ("value", "Value", 55),
            ("window", "Prior window", 70),
        ):
            self.condition_tree.heading(column, text=label)
            self.condition_tree.column(column, width=width, anchor="w")
        condition_y = ttk.Scrollbar(
            condition_shell,
            orient="vertical",
            command=self.condition_tree.yview,
        )
        condition_x = ttk.Scrollbar(
            condition_shell,
            orient="horizontal",
            command=self.condition_tree.xview,
        )
        self.condition_tree.configure(
            yscrollcommand=condition_y.set,
            xscrollcommand=condition_x.set,
        )
        self.condition_tree.grid(row=0, column=0, sticky="nsew")
        condition_y.grid(row=0, column=1, sticky="ns")
        condition_x.grid(row=1, column=0, sticky="ew")
        self.condition_tree.bind(
            "<Double-Button-1>",
            self._edit_condition,
        )
        condition_buttons = ttk.Frame(rules_frame)
        condition_buttons.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        self.add_condition_button = ttk.Button(
            condition_buttons,
            text="Add condition",
            command=self._add_condition,
            style="PL.Toolbar.TButton",
        )
        self.add_condition_button.pack(side="left")
        self.add_preprocess_condition_button = ttk.Button(
            condition_buttons,
            text="Add pre-process…",
            command=self._add_preprocess_condition,
            style="PL.Toolbar.TButton",
        )
        self.add_preprocess_condition_button.pack(side="left", padx=(5, 0))
        condition_edit_buttons = ttk.Frame(rules_frame)
        condition_edit_buttons.grid(row=3, column=0, sticky="ew", pady=(5, 0))
        self.remove_condition_button = ttk.Button(
            condition_edit_buttons,
            text="Remove",
            command=self._remove_condition,
            style="PL.Toolbar.TButton",
        )
        self.remove_condition_button.pack(side="left")
        self.clear_conditions_button = ttk.Button(
            condition_edit_buttons,
            text="Clear",
            command=self._clear_conditions,
            style="PL.Toolbar.TButton",
        )
        self.clear_conditions_button.pack(side="left", padx=(5, 0))
        formula_row = ttk.Frame(rules_frame)
        formula_row.grid(row=4, column=0, sticky="ew", pady=(9, 0))
        self.formula_button = ttk.Button(
            formula_row,
            text="Calculated tags…",
            command=self._edit_formulas,
            style="PL.Toolbar.TButton",
        )
        self.formula_button.pack(side="left")
        self.u_value_button = ttk.Button(
            formula_row,
            text="Configured U-values…",
            command=self._select_configured_u_values,
            style="PL.Toolbar.TButton",
        )
        self.u_value_button.pack(side="left", padx=(5, 0))

        marker_frame = ttk.LabelFrame(
            root,
            text="4. Events and arbitrary reference points",
            padding=9,
        )
        marker_frame.pack(fill="x", pady=(9, 0))
        marker_frame.columnconfigure(3, weight=1)
        ttk.Label(marker_frame, text="Label").grid(row=0, column=0, sticky="w")
        ttk.Label(marker_frame, text="Date and time").grid(
            row=0,
            column=1,
            sticky="w",
        )
        self.marker_label_var = tk.StringVar(value="Cleaning event")
        self.marker_time_var = tk.StringVar()
        self.marker_label_entry = ttk.Entry(
            marker_frame,
            textvariable=self.marker_label_var,
            width=24,
        )
        self.marker_label_entry.grid(row=1, column=0, sticky="ew", padx=(0, 6))
        marker_time_controls = ttk.Frame(marker_frame)
        marker_time_controls.grid(row=1, column=1, sticky="ew", padx=(0, 6))
        marker_time_controls.columnconfigure(0, weight=1)
        self.marker_time_entry = ttk.Entry(
            marker_time_controls,
            textvariable=self.marker_time_var,
            width=23,
        )
        self.marker_time_entry.grid(row=0, column=0, sticky="ew")
        self.marker_picker_button = ttk.Button(
            marker_time_controls,
            text="Pick…",
            command=lambda: self._pick_datetime(
                self.marker_time_var,
                "Choose event date and time",
            ),
        )
        self.marker_picker_button.grid(row=0, column=1, padx=(5, 0))
        self.add_marker_button = ttk.Button(
            marker_frame,
            text="Add point",
            command=self._add_marker,
        )
        self.add_marker_button.grid(row=1, column=2, padx=(0, 6))
        ttk.Label(
            marker_frame,
            text=(
                "Select a row below to use it as the before/after reference. "
                "Every point is drawn as a vertical line and included in Excel "
                "by default; clear it on Customize charts > Excel to exclude it."
            ),
            style="Sub.TLabel",
            wraplength=500,
        ).grid(row=0, column=3, rowspan=2, sticky="w")
        self.marker_tree = ttk.Treeview(
            marker_frame,
            columns=("reference", "label", "time"),
            show="headings",
            height=3,
        )
        for column, label, width in (
            ("reference", "Used for split", 95),
            ("label", "Point", 220),
            ("time", "Date and time", 180),
        ):
            self.marker_tree.heading(column, text=label)
            self.marker_tree.column(column, width=width, anchor="w")
        self.marker_tree.grid(
            row=2,
            column=0,
            columnspan=4,
            sticky="ew",
            pady=(7, 0),
        )
        self.marker_tree.bind("<<TreeviewSelect>>", self._marker_selected)
        marker_buttons = ttk.Frame(marker_frame)
        marker_buttons.grid(
            row=3,
            column=0,
            columnspan=4,
            sticky="w",
            pady=(5, 0),
        )
        self.remove_marker_button = ttk.Button(
            marker_buttons,
            text="Remove selected point",
            command=self._remove_marker,
            style="PL.Toolbar.TButton",
        )
        self.remove_marker_button.pack(side="left")
        self.clear_markers_button = ttk.Button(
            marker_buttons,
            text="Clear points",
            command=self._clear_markers,
            style="PL.Toolbar.TButton",
        )
        self.clear_markers_button.pack(side="left", padx=(5, 0))

        action_frame = ttk.Frame(root)
        action_frame.pack(fill="x", pady=(9, 0))
        self.run_button = ttk.Button(
            action_frame,
            text="Run tag analysis",
            command=self._run_analysis,
            style="PL.Primary.TButton",
        )
        self.run_button.pack(side="left")
        self.view_analysis_button = ttk.Button(
            action_frame,
            text="Open analysis tab",
            command=lambda: self.notebook.select(self.analysis_tab),
        )
        self.view_analysis_button.pack(side="left", padx=(7, 0))
        self.export_button = ttk.Button(
            action_frame,
            text="Export to Excel…",
            command=self._export_to_excel,
            state="disabled",
        )
        self.export_button.pack(side="left", padx=(7, 0))
        ttk.Label(
            action_frame,
            text=(
                f"Interactive limit: {MAX_ANALYSIS_VALUES:,} values; "
                "slider changes do not re-read the historian."
            ),
            style="Sub.TLabel",
        ).pack(side="right")

        root = self.analysis_page.content
        analysis_header = ttk.Frame(root)
        analysis_header.pack(fill="x")
        ttk.Label(
            analysis_header,
            text="Analysis Results",
            style="PL.Section.TLabel",
        ).pack(side="left")
        self.customize_button = ttk.Button(
            analysis_header,
            text="Customize charts…",
            command=self._open_custom_charts,
            state="disabled",
        )
        self.customize_button.pack(side="right")
        ttk.Label(
            root,
            text=(
                "Adjust the sliders or use chart zoom/pan; both update the "
                "live metrics. Hide unit charts or individual lines to focus "
                "the remaining panels."
            ),
            style="Sub.TLabel",
        ).pack(anchor="w", pady=(2, 8))

        slider_frame = ttk.LabelFrame(
            root,
            text="5. Live analysis window",
            padding=9,
        )
        slider_frame.pack(fill="x", pady=(9, 0))
        slider_frame.columnconfigure(1, weight=1)
        self.slider_start_var = tk.DoubleVar(value=0.0)
        self.slider_end_var = tk.DoubleVar(value=SLIDER_MAXIMUM)
        self.slider_start_label_var = tk.StringVar(value="Start: run an analysis")
        self.slider_end_label_var = tk.StringVar(value="End: run an analysis")
        ttk.Label(
            slider_frame,
            textvariable=self.slider_start_label_var,
            width=27,
        ).grid(row=0, column=0, sticky="w")
        self.start_scale = ttk.Scale(
            slider_frame,
            from_=0,
            to=SLIDER_MAXIMUM,
            variable=self.slider_start_var,
            command=lambda value: self._slider_changed("start", value),
        )
        self.start_scale.grid(row=0, column=1, sticky="ew", padx=7)
        ttk.Label(
            slider_frame,
            textvariable=self.slider_end_label_var,
            width=27,
        ).grid(row=1, column=0, sticky="w")
        self.end_scale = ttk.Scale(
            slider_frame,
            from_=0,
            to=SLIDER_MAXIMUM,
            variable=self.slider_end_var,
            command=lambda value: self._slider_changed("end", value),
        )
        self.end_scale.grid(row=1, column=1, sticky="ew", padx=7)
        self.reset_sliders_button = ttk.Button(
            slider_frame,
            text="Reset full range",
            command=self._reset_sliders,
        )
        self.reset_sliders_button.grid(row=0, column=2, rowspan=2, padx=(7, 0))
        smoothing = ttk.Frame(slider_frame)
        smoothing.grid(
            row=2,
            column=0,
            columnspan=3,
            sticky="w",
            pady=(6, 0),
        )
        self.show_rolling_average_var = tk.BooleanVar(value=True)
        self.show_rolling_average_check = ttk.Checkbutton(
            smoothing,
            text="Show rolling average",
            variable=self.show_rolling_average_var,
            command=self._rolling_average_changed,
        )
        self.show_rolling_average_check.pack(side="left")
        ttk.Label(smoothing, text="Window").pack(side="left", padx=(12, 5))
        self.rolling_average_samples_var = tk.IntVar(value=15)
        self.rolling_average_spinbox = ttk.Spinbox(
            smoothing,
            from_=2,
            to=500,
            width=7,
            textvariable=self.rolling_average_samples_var,
            command=self._rolling_average_changed,
        )
        self.rolling_average_spinbox.pack(side="left")
        self.rolling_average_spinbox.bind(
            "<Return>",
            lambda _event: self._rolling_average_changed(),
        )
        self.rolling_average_spinbox.bind(
            "<FocusOut>",
            lambda _event: self._rolling_average_changed(),
        )
        ttk.Label(
            smoothing,
            text="samples (trailing; metrics stay based on actual values)",
            style="Sub.TLabel",
        ).pack(side="left", padx=(5, 0))
        gap_options = ttk.Frame(slider_frame)
        gap_options.grid(
            row=3,
            column=0,
            columnspan=3,
            sticky="w",
            pady=(6, 0),
        )
        self.connect_discontinuities_var = tk.BooleanVar(value=False)
        self.connect_discontinuities_check = ttk.Checkbutton(
            gap_options,
            text="Connect lines across excluded or missing periods",
            variable=self.connect_discontinuities_var,
            command=self._connect_discontinuities_changed,
        )
        self.connect_discontinuities_check.pack(side="left")
        ttk.Label(
            gap_options,
            text="(off keeps valid runs separate)",
            style="Sub.TLabel",
        ).pack(side="left", padx=(5, 0))
        self.window_summary_var = tk.StringVar(
            value="Run an analysis to enable live statistics."
        )
        ttk.Label(
            slider_frame,
            textvariable=self.window_summary_var,
            style="Metric.TLabel",
        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(6, 0))

        chart_visibility_frame = ttk.LabelFrame(
            root,
            text="Charts to show",
            padding=7,
        )
        chart_visibility_frame.pack(fill="x", pady=(9, 0))
        self.chart_toggle_area = ttk.Frame(chart_visibility_frame)
        self.chart_toggle_area.pack(side="left", fill="x", expand=True)
        chart_visibility_buttons = ttk.Frame(chart_visibility_frame)
        chart_visibility_buttons.pack(side="right", padx=(8, 0))
        self.show_chart_legends_check = ttk.Checkbutton(
            chart_visibility_buttons,
            text="Show legends",
            variable=self.show_chart_legends_var,
            command=self._chart_legend_visibility_changed,
        )
        self.show_chart_legends_check.pack(side="left", padx=(0, 8))
        self.show_all_charts_button = ttk.Button(
            chart_visibility_buttons,
            text="Show all",
            command=lambda: self._set_all_chart_visibility(True),
        )
        self.show_all_charts_button.pack(side="left")
        self.hide_all_charts_button = ttk.Button(
            chart_visibility_buttons,
            text="Hide all",
            command=lambda: self._set_all_chart_visibility(False),
        )
        self.hide_all_charts_button.pack(side="left", padx=(5, 0))
        self._refresh_chart_visibility_controls()

        chart_frame = ttk.LabelFrame(
            root,
            text="Trend chart",
            padding=7,
        )
        chart_frame.pack(fill="both", expand=True, pady=(9, 0))
        self.figure = Figure(figsize=(10.8, 6.2), dpi=100)
        self.chart_canvas = FigureCanvasTkAgg(self.figure, master=chart_frame)
        self.chart_canvas.get_tk_widget().pack(fill="both", expand=True)
        self.chart_toolbar = NavigationToolbar2Tk(
            self.chart_canvas,
            chart_frame,
            pack_toolbar=False,
        )
        self.chart_toolbar.update()
        self.chart_toolbar.pack(fill="x")
        ttk.Label(
            chart_frame,
            text=HOVER_HELP,
            style="Sub.TLabel",
        ).pack(anchor="w")
        self.chart_inspector = MatplotlibValueInspector(
            self.chart_canvas,
            self.figure,
        )
        self._show_empty_chart(
            "Choose process values in Tag Setup, define any event points, then "
            "run the analysis."
        )

        metrics_frame = ttk.LabelFrame(
            root,
            text="Live engineering metrics",
            padding=7,
        )
        metrics_frame.pack(fill="both", expand=True, pady=(9, 0))
        metrics_frame.columnconfigure(0, weight=1)
        metrics_frame.rowconfigure(0, weight=1)
        metric_columns = (
            "tag",
            "units",
            "samples",
            "median",
            "before",
            "after",
            "shift",
            "shift_pct",
            "trend",
            "endpoint",
            "elapsed",
            "gap",
        )
        self.metrics_tree = ttk.Treeview(
            metrics_frame,
            columns=metric_columns,
            show="headings",
            height=8,
        )
        for column, label, width in (
            ("tag", "Tag / calculation", 180),
            ("units", "Units", 70),
            ("samples", "N", 65),
            ("median", "Median", 95),
            ("before", "Median before", 105),
            ("after", "Median after", 105),
            ("shift", "Median shift", 100),
            ("shift_pct", "Shift %", 80),
            ("trend", "Trend / hour", 100),
            ("endpoint", "Endpoint", 95),
            ("elapsed", "Time to endpoint", 115),
            ("gap", "Longest gap", 100),
        ):
            self.metrics_tree.heading(column, text=label)
            self.metrics_tree.column(column, width=width, anchor="w")
        metrics_y = ttk.Scrollbar(
            metrics_frame,
            orient="vertical",
            command=self.metrics_tree.yview,
        )
        metrics_x = ttk.Scrollbar(
            metrics_frame,
            orient="horizontal",
            command=self.metrics_tree.xview,
        )
        self.metrics_tree.configure(
            yscrollcommand=metrics_y.set,
            xscrollcommand=metrics_x.set,
        )
        self.metrics_tree.grid(row=0, column=0, sticky="nsew")
        metrics_y.grid(row=0, column=1, sticky="ns")
        metrics_x.grid(row=1, column=0, sticky="ew")
        ttk.Label(
            metrics_frame,
            text=(
                "Trend is an ordinary least-squares slope over the slider window. "
                "Time to endpoint ends at each tag's last valid sample."
            ),
            style="Sub.TLabel",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(5, 0))

        self.status_var = tk.StringVar(value="Ready")
        self.status_label = ttk.Label(
            self.shell,
            textvariable=self.status_var,
            style="Status.TLabel",
        )
        self.status_label.pack(fill="x", padx=14, pady=(4, 7))

        self._mutation_widgets = (
            self.load_config_button,
            self.save_config_button,
            self.update_config_button,
            self.delete_config_button,
            self.start_entry,
            self.end_entry,
            self.start_picker_button,
            self.end_picker_button,
            self.trend_interval_combo,
            self.tag_filter_entry,
            self.available_list,
            self.selected_list,
            self.add_tag_button,
            self.remove_tag_button,
            self.clear_tags_button,
            self.tag_drop_text,
            self.paste_tags_button,
            self.import_tags_button,
            self.add_condition_button,
            self.add_preprocess_condition_button,
            self.remove_condition_button,
            self.clear_conditions_button,
            self.formula_button,
            self.u_value_button,
            self.explore_nav_button,
        )

    def _bind_active_page_scrolling(self) -> None:
        """Route wheel events to the scrollable page in the selected tab."""
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            try:
                binding_id = self.bind(
                    sequence,
                    self._on_active_page_mousewheel,
                    add="+",
                )
            except tk.TclError:
                continue
            if binding_id:
                self._page_wheel_bindings.append((sequence, binding_id))

    def _active_scroll_page(self) -> ScrollablePage:
        try:
            selected_tab = self.notebook.select()
        except tk.TclError:
            selected_tab = ""
        if selected_tab == str(self.analysis_tab):
            return self.analysis_page
        return self.setup_page

    def _on_active_page_mousewheel(self, event: tk.Event) -> str | None:
        page = self._active_scroll_page()
        steps = page._wheel_steps(event)
        if not steps:
            return None
        widget = getattr(event, "widget", page.canvas)
        if page._inner_widget_can_scroll(widget, steps):
            # The widget class binding has already handled its own scrolling.
            return "break"
        page.canvas.yview_scroll(steps * 3, "units")
        return "break"

    def _refresh_saved_configs(
        self,
        selected_path: Path | None = None,
    ) -> None:
        self.saved_config_paths = {
            label: path
            for label, path in list_tag_analysis_configs(
                SAVED_TAG_ANALYSIS_DIR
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
            self.delete_config_button,
        ):
            button.configure(state=state)

    def _current_tag_analysis_config(
        self,
        name: str,
    ) -> TagAnalysisConfig:
        start = parse_datetime(self.start_var.get())
        end = parse_datetime(self.end_var.get(), end_of_day=True)
        if end < start:
            raise ValueError(
                "End date/time must be on or after the start date/time."
            )
        try:
            rolling_samples = int(self.rolling_average_samples_var.get())
        except (tk.TclError, TypeError, ValueError) as exc:
            raise ValueError(
                "Enter a rolling-average window from 2 to 500 samples."
            ) from exc
        visibility = dict(self.saved_chart_visibility)
        visibility.update(
            {
                unit: variable.get()
                for unit, variable in self.chart_visibility_vars.items()
            }
        )
        series_visibility = dict(self.saved_series_visibility)
        series_visibility.update(
            {
                key: variable.get()
                for key, variable in self.series_visibility_vars.items()
            }
        )
        identities = (
            *self.selected_tags,
            *configured_u_identities(self.u_value_equipment_ids),
            *(formula.identity for formula in self.formulas),
        )
        plot_styles = tuple(
            SeriesStyle(identity, style)
            for identity in identities
            if (
                style := self.series_styles.get(
                    identity.key,
                    PLOT_STYLE_LINE,
                )
            )
            != PLOT_STYLE_LINE
        )
        return TagAnalysisConfig(
            name=name.strip(),
            start_text=self.start_var.get().strip(),
            end_text=self.end_var.get().strip(),
            selected_tags=tuple(self.selected_tags),
            conditions=tuple(self.conditions),
            preprocess_conditions=tuple(self.preprocess_conditions),
            u_value_equipment_ids=tuple(self.u_value_equipment_ids),
            formulas=tuple(self.formulas),
            markers=tuple(self.markers),
            reference_marker_index=self.reference_marker_index,
            sample_seconds=trend_interval_seconds(
                self.trend_interval_var.get()
            ),
            show_rolling_average=self.show_rolling_average_var.get(),
            rolling_average_samples=rolling_samples,
            connect_discontinuities=self.connect_discontinuities_var.get(),
            chart_visibility=tuple(sorted(visibility.items())),
            series_visibility=tuple(
                SeriesVisibility(identity, series_visibility[identity.key])
                for identity in identities
                if identity.key in series_visibility
            ),
            plot_styles=plot_styles,
        )

    def _save_config_as(self) -> None:
        name = simpledialog.askstring(
            "Save Tag Analysis configuration",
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
            path = config_path_for_name(name)
            if path.exists() and not messagebox.askyesno(
                "Replace configuration",
                f"A Tag Analysis configuration named {name!r} already "
                "exists. Replace it?",
                parent=self,
            ):
                return
            save_tag_analysis_config(
                path,
                self._current_tag_analysis_config(name),
            )
        except Exception as exc:
            messagebox.showerror(
                "Save Tag Analysis configuration",
                str(exc),
                parent=self,
            )
            return
        self.active_config_path = path
        self._refresh_saved_configs(path)
        self.status_var.set(f"Saved Tag Analysis configuration {name!r}")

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
            save_tag_analysis_config(
                path,
                self._current_tag_analysis_config(name),
            )
        except Exception as exc:
            messagebox.showerror(
                "Update Tag Analysis configuration",
                str(exc),
                parent=self,
            )
            return
        self.active_config_path = path
        self._refresh_saved_configs(path)
        self.status_var.set(f"Updated Tag Analysis configuration {name!r}")

    def _delete_saved_config(self) -> None:
        path = self._selected_config_path()
        if path is None:
            messagebox.showwarning(
                "Delete configuration",
                "Choose a saved configuration first.",
                parent=self,
            )
            return
        name = self.saved_config_var.get()
        if not messagebox.askyesno(
            "Delete configuration",
            f"Delete the saved Tag Analysis configuration {name!r}?",
            parent=self,
        ):
            return
        try:
            path.unlink()
        except OSError as exc:
            messagebox.showerror(
                "Delete Tag Analysis configuration",
                str(exc),
                parent=self,
            )
            return
        if self.active_config_path == path:
            self.active_config_path = None
        self._refresh_saved_configs()
        self.status_var.set(f"Deleted Tag Analysis configuration {name!r}")

    def _load_saved_config(self) -> None:
        path = self._selected_config_path()
        if path is None:
            messagebox.showwarning(
                "Load configuration",
                "Choose a saved configuration first.",
                parent=self,
            )
            return
        try:
            config = load_tag_analysis_config(path)
        except Exception as exc:
            messagebox.showerror(
                "Load Tag Analysis configuration",
                str(exc),
                parent=self,
            )
            return
        self._apply_tag_analysis_config(config, path)

    def _apply_tag_analysis_config(
        self,
        config: TagAnalysisConfig,
        path: Path | None = None,
    ) -> None:
        self._invalidate_data(
            f"Loading configuration {config.name!r}…"
        )
        available_by_key = {
            identity.key: identity
            for identity in self.tags
        }
        self.selected_tags, missing_selected = resolve_config_identities(
            config.selected_tags,
            self.tags,
        )
        missing_conditions: list[TagIdentity] = []
        conditions: list[Condition] = []
        for saved in config.conditions:
            identity = available_by_key.get(saved.identity.key)
            if identity is None:
                missing_conditions.append(saved.identity)
            elif identity.numeric:
                conditions.append(
                    Condition(identity, saved.operator, saved.value)
                )
        preprocess_conditions: list[PreprocessCondition] = []
        for saved in config.preprocess_conditions:
            condition = saved.condition
            identity = available_by_key.get(condition.identity.key)
            if identity is None:
                missing_conditions.append(condition.identity)
            elif identity.numeric:
                preprocess_conditions.append(
                    PreprocessCondition(
                        Condition(
                            identity,
                            condition.operator,
                            condition.value,
                        ),
                        saved.lookback,
                    )
                )
        self.conditions = conditions
        self.preprocess_conditions = preprocess_conditions
        self.u_value_equipment_ids = list(config.u_value_equipment_ids)
        self.formulas = list(config.formulas)
        self.markers = list(config.markers)
        self.reference_marker_index = config.reference_marker_index
        self.trend_interval_var.set(
            trend_interval_label(config.sample_seconds)
        )
        self.show_rolling_average_var.set(config.show_rolling_average)
        self.rolling_average_samples_var.set(
            config.rolling_average_samples
        )
        self.connect_discontinuities_var.set(
            config.connect_discontinuities
        )
        self.saved_chart_visibility = dict(config.chart_visibility)
        self.saved_series_visibility = {
            item.identity.key: item.visible
            for item in config.series_visibility
        }
        self.series_styles = {
            item.identity.key: normalize_plot_style(item.style)
            for item in config.plot_styles
        }
        for formula in self.formulas:
            self.series_styles.setdefault(
                formula.identity.key,
                normalize_plot_style(formula.plot_style),
            )
        self.start_var.set(config.start_text)
        self.end_var.set(config.end_text)
        self._refresh_selected()
        self._refresh_conditions()
        self._refresh_formula_count()
        self._refresh_u_value_count()
        self._refresh_markers()
        if self.markers:
            reference = self._reference_marker() or self.markers[0]
            self.marker_time_var.set(
                reference.time.strftime("%Y-%m-%d %H:%M:%S")
            )
        self.marker_label_var.set(f"Event {len(self.markers) + 1}")
        self._refresh_chart_visibility_controls()
        self.active_config_path = path
        self._refresh_saved_configs(path)
        missing_formula_inputs = [
            variable.identity
            for formula in self.formulas
            for variable in formula.variables
            if variable.identity.server != "CALCULATED"
            and variable.identity.key not in available_by_key
        ]
        missing = [
            *missing_selected,
            *missing_conditions,
            *missing_formula_inputs,
        ]
        self.status_var.set(
            f"Loaded Tag Analysis configuration {config.name!r}: "
            f"{len(self.selected_tags)} tags, "
            f"{len(self.conditions) + len(self.preprocess_conditions)} "
            "conditions, and "
            f"{len(self.markers)} event points. Run the analysis to "
            "read fresh historian values."
        )
        if missing:
            unique_missing = {
                identity.key: identity
                for identity in missing
            }
            examples = ", ".join(
                identity.tag
                for identity in list(unique_missing.values())[:8]
            )
            messagebox.showwarning(
                "Load Tag Analysis configuration",
                f"{len(unique_missing)} saved tag reference(s) are not "
                f"available in the current historian tag list and were "
                f"skipped: {examples}",
                parent=self,
            )

    def _load_source(self) -> None:
        self._set_busy(True, "Loading searchable historian tags…")

        def load():
            return load_source_data(self.repository)

        self._background(load, self._source_loaded)

    def _source_loaded(self, result) -> None:
        (start, end, _rows), tags, warning = result
        self.live_tags = [tag for tag in tags if tag.numeric]
        self.tags = [
            *self.live_tags,
            *(
                tag
                for item in self.workspace_imports
                for tag in item.tags
                if tag.numeric
            ),
        ]
        self._apply_filter()
        if start is not None and end is not None:
            self.start_var.set(start.strftime("%Y-%m-%d %H:%M:%S"))
            self.end_var.set(end.strftime("%Y-%m-%d %H:%M:%S"))
            self.marker_time_var.set(
                (start + (end - start) / 2).strftime("%Y-%m-%d %H:%M:%S")
            )
            self.coverage_var.set(
                f"{self.repository.source.label}: {len(self.tags):,} numeric tags; "
                f"{start:%Y-%m-%d %H:%M} through {end:%Y-%m-%d %H:%M}"
            )
        else:
            self.coverage_var.set(
                f"{self.repository.source.label}: {len(self.tags):,} numeric tags"
            )
        if warning:
            self._set_busy(
                False,
                f"Tag list loaded; historian values are unavailable: {warning}",
            )
        else:
            self._set_busy(
                False,
                f"Loaded {len(self.tags):,} numeric tag identities",
            )
        self._load_integrated_workspace_entry()

    def _load_integrated_workspace_entry(self) -> None:
        if self._workspace_entry_loaded:
            return
        self._workspace_entry_loaded = True
        config = self._pending_workspace_config
        self._pending_workspace_config = None
        if config is None:
            return
        self._apply_tag_analysis_config(config)
        inherited_values = (
            len(config.selected_tags)
            + len(config.u_value_equipment_ids)
            + len(config.formulas)
        )
        self.status_var.set(
            (
                "Event Analysis inherited the dates, selected values, conditions, "
                "and calculations from Explore."
                if inherited_values
                else "Start with the event or process question, then choose the "
                "values and operating conditions to compare."
            )
        )

    def apply_workspace_config(
        self,
        config: TagAnalysisConfig,
        imports: Sequence[TransientImport] = (),
    ) -> None:
        """Apply shared Explore state now, or after the tag catalog is ready."""
        self.workspace_imports = tuple(imports)
        self.repository.set_imports(self.workspace_imports)
        self.tags = [
            *self.live_tags,
            *(
                tag
                for item in self.workspace_imports
                for tag in item.tags
                if tag.numeric
            ),
        ]
        self._apply_filter()
        if not self._workspace_entry_loaded:
            self._pending_workspace_config = config
            return
        self._apply_tag_analysis_config(config)
        inherited_values = (
            len(config.selected_tags)
            + len(config.u_value_equipment_ids)
            + len(config.formulas)
        )
        self.status_var.set(
            (
                "Event Analysis inherited the dates, selected values, conditions, "
                "and calculations from Explore."
                if inherited_values
                else "Start with the event or process question, then choose the "
                "values and operating conditions to compare."
            )
        )

    def _open_explore_workspace(self) -> None:
        if self._busy:
            self.workspace_view_var.set("event-analysis")
            return
        try:
            config = self._current_tag_analysis_config("Current study")
        except Exception as exc:
            self.workspace_view_var.set("event-analysis")
            messagebox.showerror(
                "Return to Explore",
                str(exc),
                parent=self._dialog_parent(),
            )
            return
        callback = self._on_explore_callback
        if callback is None:
            self.workspace_view_var.set("event-analysis")
            self.status_var.set(
                "Open the main LENZ workspace to switch to Explore."
            )
            return
        callback(config)

    def _background(self, job: Callable, on_success: Callable) -> None:
        def worker() -> None:
            try:
                result = job()
            except Exception as exc:
                details = traceback.format_exc()
                self.after(
                    0,
                    lambda error=exc, trace=details: self._background_error(
                        error,
                        trace,
                    ),
                )
            else:
                self.after(0, lambda: on_success(result))

        threading.Thread(target=worker, daemon=True).start()

    def _background_error(self, error: Exception, details: str) -> None:
        self._set_busy(False, "Operation failed")
        messagebox.showerror(
            "Tag analysis",
            f"{error}\n\nTechnical details:\n{details[-1800:]}",
            parent=self,
        )

    def _set_busy(self, busy: bool, message: str) -> None:
        self._busy = busy
        self.run_button.configure(state="disabled" if busy else "normal")
        self.saved_config_combo.configure(
            state="disabled" if busy else "readonly"
        )
        self.customize_button.configure(
            state=(
                "disabled"
                if busy or not self.chart_identities
                else "normal"
            )
        )
        self.export_button.configure(
            state=(
                "disabled"
                if busy or self.last_request is None or self.last_summary is None
                else "normal"
            )
        )
        for widget in self._mutation_widgets:
            try:
                widget.configure(state="disabled" if busy else "normal")
            except tk.TclError:
                pass
        if not busy:
            self.trend_interval_combo.configure(state="normal")
        if not busy:
            self._update_saved_config_actions()
        self.status_var.set(message)

    def _inputs_changed(self, *_args) -> None:
        if self.last_request is not None:
            self._invalidate_data("Range or interval changed; run the analysis again.")

    def _pick_datetime(self, variable: tk.StringVar, title: str) -> None:
        dialog = DateTimeDialog(self, title=title, value=variable.get())
        self.wait_window(dialog)
        if dialog.result is not None:
            variable.set(dialog.result)

    def _schedule_filter(self, *_args) -> None:
        if self._filter_after_id is not None:
            self.after_cancel(self._filter_after_id)
        self._filter_after_id = self.after(150, self._apply_filter)

    def _apply_filter(self) -> None:
        self._filter_after_id = None
        needle = self.tag_filter_var.get().strip().casefold()
        selected_keys = {tag.key for tag in self.selected_tags}
        self.filtered_tags = [
            tag
            for tag in self.tags
            if tag.key not in selected_keys
            and (
                not needle
                or needle in tag.tag.casefold()
                or needle in tag.description.casefold()
                or needle in tag.area.casefold()
                or needle in tag.units.casefold()
            )
        ]
        self.available_list.delete(0, "end")
        for tag in self.filtered_tags:
            self.available_list.insert("end", tag.display)

    def _refresh_selected(self) -> None:
        self.selected_list.delete(0, "end")
        for tag in self.selected_tags:
            self.selected_list.insert("end", tag.display)
        self._apply_filter()

    def _add_selected(self) -> None:
        additions = [
            self.filtered_tags[index]
            for index in self.available_list.curselection()
        ]
        self._add_tags(additions)

    def _add_tags(self, additions: Sequence[TagIdentity]) -> None:
        existing = {tag.key for tag in self.selected_tags}
        unique = [tag for tag in additions if tag.key not in existing]
        capacity = (
            MAX_ANALYSIS_TAGS
            - len(self.selected_tags)
            - len(self.u_value_equipment_ids)
        )
        accepted = unique[: max(0, capacity)]
        self.selected_tags.extend(accepted)
        self._refresh_selected()
        if accepted:
            self._invalidate_data(
                f"Added {len(accepted)} tag(s); run the analysis."
            )
        if len(unique) > len(accepted):
            messagebox.showwarning(
                "Tag analysis",
                f"Only {MAX_ANALYSIS_TAGS} tags and U-value trends can be "
                "analyzed at once.",
                parent=self,
            )

    def _remove_selected(self) -> None:
        indexes = set(self.selected_list.curselection())
        if not indexes:
            return
        self.selected_tags = [
            tag
            for index, tag in enumerate(self.selected_tags)
            if index not in indexes
        ]
        self._refresh_selected()
        self._invalidate_data("Tag selection changed; run the analysis again.")

    def _clear_selected(self) -> None:
        if not self.selected_tags:
            return
        self.selected_tags.clear()
        self._refresh_selected()
        self._invalidate_data("Cleared selected tags.")

    def _paste_tags(self) -> None:
        try:
            text = self.clipboard_get()
        except tk.TclError:
            messagebox.showwarning(
                "Tag analysis",
                "The clipboard does not contain text.",
                parent=self,
            )
            return
        self.tag_drop_text.delete("1.0", "end")
        self.tag_drop_text.insert("1.0", text)
        self._add_dropped_tags()

    def _handle_tag_drop(self, event):
        self.tag_drop_text.delete("1.0", "end")
        self.tag_drop_text.insert("1.0", event.data)
        self._add_dropped_tags()
        return event.action

    def _add_dropped_tags(self) -> str:
        text = self.tag_drop_text.get("1.0", "end-1c")
        if not text.strip():
            messagebox.showwarning(
                "Tag analysis",
                "Drag or paste at least one tag identity.",
                parent=self,
            )
            return "break"
        result = resolve_tag_import(text, self.tags, self.selected_tags)
        self._add_tags(result.additions)
        if result.additions:
            self.tag_drop_text.delete("1.0", "end")
        problems: list[str] = []
        if result.not_found:
            problems.append(
                "Not found:\n" + "\n".join(result.not_found[:5])
            )
        if result.malformed:
            problems.append(
                "Could not read:\n" + "\n".join(result.malformed[:5])
            )
        if problems:
            messagebox.showwarning(
                "Tag analysis",
                "\n\n".join(problems),
                parent=self,
            )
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
        dialog = ConditionDialog(
            self,
            self.tags,
            max_conditions=remaining,
        )
        self.wait_window(dialog)
        if dialog.result:
            self.conditions.extend(dialog.result)
            self._refresh_conditions()
            self._invalidate_data("Conditions changed; run the analysis again.")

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
        dialog = ConditionDialog(
            self,
            self.tags,
            max_conditions=remaining,
        )
        self.wait_window(dialog)
        if not dialog.result:
            return
        lookback_minutes = self._ask_preprocess_lookback(
            initialvalue=60,
        )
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
        self._invalidate_data(
            "Pre-process conditions changed; run the analysis again."
        )

    def _ask_preprocess_lookback(
        self,
        *,
        initialvalue: int,
    ) -> int | None:
        return simpledialog.askinteger(
            "Pre-process condition",
            (
                "Keep analyzed points when this condition matched shortly "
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
            self.conditions
            if kind == "same"
            else self.preprocess_conditions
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
        if kind == "same":
            existing = self.conditions[index]
        else:
            existing = self.preprocess_conditions[index].condition
        dialog_tags: tuple[TagIdentity, ...] = tuple(self.tags)
        if not any(
            identity.key == existing.identity.key
            for identity in dialog_tags
        ):
            dialog_tags = (*dialog_tags, existing.identity)
        remaining = MAX_CONDITIONS - (
            len(self.conditions) + len(self.preprocess_conditions)
        ) + 1
        dialog = ConditionDialog(
            self,
            dialog_tags,
            initial=existing.identity,
            initial_conditions=(existing,),
            max_conditions=remaining,
        )
        self.wait_window(dialog)
        if not dialog.result:
            return "break"
        if kind == "same":
            self.conditions[index : index + 1] = dialog.result
            message = "Conditions changed; run the analysis again."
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
            message = (
                "Pre-process conditions changed; run the analysis again."
            )
        self._refresh_conditions()
        self._invalidate_data(message)
        return "break"

    def _remove_condition(self) -> None:
        selected = set(self.condition_tree.selection())
        if not selected:
            return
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
        self._invalidate_data("Conditions changed; run the analysis again.")

    def _clear_conditions(self) -> None:
        if not self.conditions and not self.preprocess_conditions:
            return
        self.conditions.clear()
        self.preprocess_conditions.clear()
        self._refresh_conditions()
        self._invalidate_data("Conditions cleared; run the analysis again.")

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

    def _edit_formulas(self) -> None:
        if (
            not self.selected_tags
            and not self.u_value_equipment_ids
            and not self.formulas
        ):
            messagebox.showwarning(
                "Calculated tags",
                "Select at least one source tag first.",
                parent=self,
            )
            return
        inputs = [tag for tag in self.selected_tags if tag.numeric]
        inputs.extend(configured_u_identities(self.u_value_equipment_ids))
        inputs.extend(formula.identity for formula in self.formulas)
        dialog = FormulaDialog(self, inputs, self.formulas)
        self.wait_window(dialog)
        if dialog.result is None:
            return
        self.formulas = dialog.result
        valid_formula_keys = {formula.identity.key for formula in self.formulas}
        self.series_styles = {
            key: value
            for key, value in self.series_styles.items()
            if key[0] != "CALCULATED" or key in valid_formula_keys
        }
        for formula in self.formulas:
            self.series_styles[formula.identity.key] = normalize_plot_style(
                formula.plot_style
            )
        count = len(self.formulas)
        self._refresh_formula_count()
        if self.raw_rows and self.last_request is not None:
            self._rebuild_analysis_rows()
            self._reset_sliders()
            self.status_var.set(
                f"Updated {count} calculated tag(s) without re-reading the historian"
            )
        else:
            self._invalidate_data(
                "Calculated tags changed; run the analysis."
            )

    def _refresh_formula_count(self) -> None:
        count = len(self.formulas)
        self.formula_button.configure(
            text=(
                f"Calculated tags… ({count})"
                if count
                else "Calculated tags…"
            )
        )

    def _select_configured_u_values(self) -> None:
        dialog = ConfiguredUValueDialog(
            self,
            self.u_value_equipment_ids,
            maximum_selections=MAX_ANALYSIS_TAGS - len(self.selected_tags),
        )
        self.wait_window(dialog)
        if dialog.result is None:
            return
        if len(self.selected_tags) + len(dialog.result) > MAX_ANALYSIS_TAGS:
            messagebox.showwarning(
                "Configured U-values",
                f"Tag Analysis supports up to {MAX_ANALYSIS_TAGS} displayed "
                "tags and U-value trends.",
                parent=self,
            )
            return
        self.u_value_equipment_ids = dialog.result
        self._refresh_u_value_count()
        self._invalidate_data("Configured U-values changed; run the analysis.")

    def _refresh_u_value_count(self) -> None:
        count = len(self.u_value_equipment_ids)
        self.u_value_button.configure(
            text=(
                f"Configured U-values… ({count})"
                if count
                else "Configured U-values…"
            )
        )

    def _add_marker(self) -> None:
        label = self.marker_label_var.get().strip()
        if not label:
            messagebox.showwarning(
                "Reference point",
                "Enter a label for the point.",
                parent=self,
            )
            return
        try:
            marker_time = parse_datetime(self.marker_time_var.get())
        except ValueError as exc:
            messagebox.showwarning(
                "Reference point",
                str(exc),
                parent=self,
            )
            return
        self.markers.append(AnalysisMarker(label, marker_time))
        self.reference_marker_index = len(self.markers) - 1
        self.marker_label_var.set(f"Event {len(self.markers) + 1}")
        self._refresh_markers()
        self._close_custom_plot()
        self._schedule_recalculate()

    def _marker_selected(self, _event=None) -> None:
        selection = self.marker_tree.selection()
        if not selection:
            return
        selected_index = int(selection[0])
        if selected_index == self.reference_marker_index:
            return
        self.reference_marker_index = selected_index
        self._refresh_markers()
        self._close_custom_plot()
        self._schedule_recalculate()

    def _remove_marker(self) -> None:
        indexes = sorted(
            (int(item) for item in self.marker_tree.selection()),
            reverse=True,
        )
        if not indexes:
            return
        for index in indexes:
            self.markers.pop(index)
        if not self.markers:
            self.reference_marker_index = None
        elif self.reference_marker_index is None:
            self.reference_marker_index = 0
        else:
            self.reference_marker_index = min(
                self.reference_marker_index,
                len(self.markers) - 1,
            )
        self._refresh_markers()
        self._close_custom_plot()
        self._schedule_recalculate()

    def _clear_markers(self) -> None:
        self.markers.clear()
        self.reference_marker_index = None
        self._refresh_markers()
        self._close_custom_plot()
        self._schedule_recalculate()

    def _refresh_markers(self) -> None:
        self.marker_tree.delete(*self.marker_tree.get_children())
        for index, marker in enumerate(self.markers):
            self.marker_tree.insert(
                "",
                "end",
                iid=str(index),
                values=(
                    "Reference"
                    if index == self.reference_marker_index
                    else "",
                    marker.label,
                    marker.time.strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
        if (
            self.reference_marker_index is not None
            and 0 <= self.reference_marker_index < len(self.markers)
        ):
            self.marker_tree.selection_set(str(self.reference_marker_index))

    def _reference_marker(self) -> AnalysisMarker | None:
        if (
            self.reference_marker_index is None
            or self.reference_marker_index < 0
            or self.reference_marker_index >= len(self.markers)
        ):
            return None
        return self.markers[self.reference_marker_index]

    def _request(self) -> QueryRequest:
        selected: dict[tuple[str, str, str], TagIdentity] = {
            tag.key: tag for tag in self.selected_tags
        }
        for identity in configured_u_input_identities(
            self.u_value_equipment_ids
        ):
            selected.setdefault(identity.key, identity)
        return QueryRequest(
            selected_tags=tuple(selected.values()),
            conditions=tuple(self.conditions),
            start=parse_datetime(self.start_var.get()),
            end=parse_datetime(self.end_var.get(), end_of_day=True),
            sample_seconds=trend_interval_seconds(
                self.trend_interval_var.get()
            ),
        )

    def _run_analysis(self) -> None:
        if not self.selected_tags and not self.u_value_equipment_ids:
            messagebox.showwarning(
                "Event Analysis",
                "Choose at least one process value or configured U-value before "
                "running the analysis.",
                parent=self,
            )
            return
        try:
            request = self._request()
            formula_definitions = validate_formula_definitions(
                self.formulas,
                (
                    *tuple(tag for tag in self.selected_tags if tag.numeric),
                    *configured_u_identities(self.u_value_equipment_ids),
                ),
            )
        except ValueError as exc:
            messagebox.showwarning("Tag analysis", str(exc), parent=self)
            return
        self.formulas = list(formula_definitions)
        self._set_busy(True, "Reading historian values and applying conditions…")
        repository = self.repository
        preprocess_conditions = tuple(self.preprocess_conditions)

        def query():
            preload_identities: dict[tuple[str, str, str], TagIdentity] = {
                identity.key: identity
                for identity in request.selected_tags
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
                for preprocess in preprocess_conditions:
                    preload_identities.setdefault(
                        preprocess.condition.identity.key,
                        preprocess.condition.identity,
                    )
            preload = getattr(repository, "preload", None)
            if callable(preload):
                preload(
                    QueryRequest(
                        selected_tags=tuple(preload_identities.values()),
                        conditions=(),
                        start=preload_start,
                        end=request.end,
                        sample_seconds=request.sample_seconds,
                    )
                )
            summary = repository.summarize(request)
            rows = _read_analysis_rows(repository, request, summary)
            if not preprocess_conditions:
                return request, summary, rows

            trigger_identities: list[TagIdentity] = []
            seen: set[tuple[str, str, str]] = set()
            for item in preprocess_conditions:
                identity = item.condition.identity
                if identity.key not in seen:
                    trigger_identities.append(identity)
                    seen.add(identity.key)
            maximum_lookback = max(
                item.lookback for item in preprocess_conditions
            )
            trigger_request = QueryRequest(
                selected_tags=tuple(trigger_identities),
                conditions=(),
                start=request.start - maximum_lookback,
                end=request.end,
                sample_seconds=request.sample_seconds,
            )
            trigger_summary = repository.summarize(trigger_request)
            total_values = summary.result_rows + trigger_summary.result_rows
            if total_values > MAX_ANALYSIS_VALUES:
                raise ValueError(
                    "The output and pre-process trigger reads contain "
                    f"{total_values:,} values. Narrow the date range, tag "
                    f"selection, or lookback to {MAX_ANALYSIS_VALUES:,} "
                    "combined values or fewer."
                )
            trigger_rows = _read_analysis_rows(
                repository,
                trigger_request,
                trigger_summary,
            )
            filtered_rows = filter_rows_by_preprocess_conditions(
                rows,
                trigger_rows,
                preprocess_conditions,
            )
            filtered_summary = QuerySummary(
                result_rows=len(filtered_rows),
                matching_timestamps=len(
                    {
                        row[0]
                        for row in filtered_rows
                        if row and isinstance(row[0], datetime)
                    }
                ),
            )
            detail = (
                summary.result_rows,
                len(filtered_rows),
                len(preprocess_conditions),
            )
            return request, filtered_summary, filtered_rows, detail

        self._background(query, self._analysis_loaded)

    def _analysis_loaded(self, result) -> None:
        request, summary, rows = result[:3]
        preprocess_detail = result[3] if len(result) > 3 else None
        self.last_request = request
        self.last_summary = summary
        self.raw_rows = rows
        self._rebuild_analysis_rows()
        self.slider_start_var.set(0.0)
        self.slider_end_var.set(SLIDER_MAXIMUM)
        self._refresh_analysis()
        self.notebook.select(self.analysis_tab)
        self.analysis_page.canvas.yview_moveto(0)
        status = (
            f"Analyzed {summary.result_rows:,} values at "
            f"{summary.matching_timestamps:,} matching timestamps using "
            f"{trend_interval_label(request.sample_seconds)} intervals"
        )
        if preprocess_detail is not None:
            before_count, after_count, condition_count = preprocess_detail
            status += (
                f" • pre-process kept {after_count:,} of "
                f"{before_count:,} values using {condition_count} prior rule(s)"
            )
        self._set_busy(False, status)

    def _rebuild_analysis_rows(self) -> None:
        u_value_rows = calculate_configured_u_rows(
            self.u_value_equipment_ids,
            self.raw_rows,
        )
        calculated = calculate_formula_rows(
            self.formulas,
            (*self.raw_rows, *u_value_rows),
        )
        self.analysis_rows = (*self.raw_rows, *u_value_rows, *calculated)
        self.chart_identities = (
            *tuple(tag for tag in self.selected_tags if tag.numeric),
            *configured_u_identities(self.u_value_equipment_ids),
            *tuple(formula.identity for formula in self.formulas),
        )
        self.series_cache = numeric_series(
            self.analysis_rows,
            self.chart_identities,
        )
        self.display_rows = downsample_rows(
            self.analysis_rows,
            self.chart_identities,
            maximum_points_per_series=CHART_POINTS_PER_SERIES,
        )
        self.custom_plot_tags = self.chart_identities
        self.custom_excel_tags = self.chart_identities
        self._refresh_chart_visibility_controls()
        self.customize_button.configure(
            state="normal" if self.chart_identities else "disabled"
        )
        self._close_custom_plot()

    def _invalidate_data(self, message: str) -> None:
        self.last_request = None
        self.last_summary = None
        self.raw_rows = ()
        self.analysis_rows = ()
        self.display_rows = ()
        self.chart_identities = ()
        self.series_cache = {}
        self._refresh_chart_visibility_controls()
        self.export_button.configure(state="disabled")
        self.metrics_tree.delete(*self.metrics_tree.get_children())
        self.customize_button.configure(state="disabled")
        self.slider_start_label_var.set("Start: run an analysis")
        self.slider_end_label_var.set("End: run an analysis")
        self.window_summary_var.set("Run an analysis to enable live statistics.")
        self._close_custom_plot()
        self._show_empty_chart(message)
        self.status_var.set(message)

    def _slider_changed(self, which: str, value: str) -> None:
        if self.last_request is None or self._syncing_chart_window:
            return
        self._cancel_chart_xlim_sync()
        position = float(value)
        minimum_gap = 1.0
        if which == "start":
            maximum = self.slider_end_var.get() - minimum_gap
            if position > maximum:
                self.slider_start_var.set(maximum)
        else:
            minimum = self.slider_start_var.get() + minimum_gap
            if position < minimum:
                self.slider_end_var.set(minimum)
        self._schedule_recalculate()

    def _reset_sliders(self) -> None:
        self._cancel_chart_xlim_sync()
        self.slider_start_var.set(0.0)
        self.slider_end_var.set(SLIDER_MAXIMUM)
        self._schedule_recalculate()

    def _rolling_average_window(
        self,
        *,
        show_warning: bool = False,
    ) -> int | None:
        try:
            value = int(self.rolling_average_samples_var.get())
        except (tk.TclError, TypeError, ValueError):
            value = 0
        if 2 <= value <= 500:
            return value
        if show_warning:
            messagebox.showwarning(
                "Rolling average",
                "Enter a rolling-average window from 2 to 500 samples.",
                parent=self,
            )
            self.rolling_average_spinbox.focus_set()
        return None

    def _rolling_average_changed(self) -> None:
        if (
            self.show_rolling_average_var.get()
            and self._rolling_average_window(show_warning=True) is None
        ):
            return
        self._schedule_recalculate()

    def _refresh_chart_visibility_controls(self) -> None:
        if not hasattr(self, "chart_toggle_area"):
            return
        previous_units = dict(self.saved_chart_visibility)
        previous_units.update(
            {
                unit: variable.get()
                for unit, variable in self.chart_visibility_vars.items()
            }
        )
        previous_series = dict(self.saved_series_visibility)
        previous_series.update(
            {
                key: variable.get()
                for key, variable in self.series_visibility_vars.items()
            }
        )
        for child in self.chart_toggle_area.winfo_children():
            child.destroy()
        unit_identities: dict[str, list[TagIdentity]] = {}
        for identity in self.chart_identities:
            unit = identity.units.strip() or "Value"
            unit_identities.setdefault(unit, []).append(identity)
        self.chart_visibility_vars = {}
        self.series_visibility_vars = {}
        if not unit_identities:
            ttk.Label(
                self.chart_toggle_area,
                text="Run an analysis to populate chart visibility controls.",
                style="Sub.TLabel",
            ).grid(row=0, column=0, sticky="w")
            return
        for index, (unit, identities) in enumerate(unit_identities.items()):
            unit_visible = previous_units.get(unit, True)
            series_values = {
                identity.key: previous_series.get(identity.key, unit_visible)
                for identity in identities
            }
            unit_variable = tk.BooleanVar(value=any(series_values.values()))
            self.chart_visibility_vars[unit] = unit_variable
            unit_frame = ttk.Frame(self.chart_toggle_area)
            unit_frame.grid(row=index, column=0, sticky="w", pady=1)
            ttk.Checkbutton(
                unit_frame,
                text=f"{unit} ({len(identities)} series)",
                variable=unit_variable,
                command=lambda selected_unit=unit: (
                    self._chart_visibility_changed(selected_unit)
                ),
            ).grid(
                row=0,
                column=0,
                rowspan=max(1, (len(identities) + 1) // 2),
                sticky="nw",
                padx=(0, 12),
            )
            for series_index, identity in enumerate(identities):
                series_variable = tk.BooleanVar(
                    value=series_values[identity.key]
                )
                self.series_visibility_vars[identity.key] = series_variable
                self.saved_series_visibility[identity.key] = (
                    series_variable.get()
                )
                ttk.Checkbutton(
                    unit_frame,
                    text=identity.tag,
                    variable=series_variable,
                    command=lambda selected_identity=identity: (
                        self._series_chart_visibility_changed(
                            selected_identity
                        )
                    ),
                ).grid(
                    row=series_index // 2,
                    column=(series_index % 2) + 1,
                    sticky="w",
                    padx=(0, 12),
                )
            self.saved_chart_visibility[unit] = unit_variable.get()

    def _chart_visibility_changed(self, unit: str) -> None:
        visible = self.chart_visibility_vars[unit].get()
        self.saved_chart_visibility[unit] = visible
        for identity in self.chart_identities:
            identity_unit = identity.units.strip() or "Value"
            if identity_unit != unit:
                continue
            variable = self.series_visibility_vars.get(identity.key)
            if variable is not None:
                variable.set(visible)
                self.saved_series_visibility[identity.key] = visible
        self._schedule_recalculate()

    def _connect_discontinuities_changed(self) -> None:
        self._schedule_recalculate()

    def _series_chart_visibility_changed(
        self,
        identity: TagIdentity,
    ) -> None:
        variable = self.series_visibility_vars[identity.key]
        self.saved_series_visibility[identity.key] = variable.get()
        unit = identity.units.strip() or "Value"
        unit_visible = any(
            self.series_visibility_vars[item.key].get()
            for item in self.chart_identities
            if (item.units.strip() or "Value") == unit
            and item.key in self.series_visibility_vars
        )
        self.chart_visibility_vars[unit].set(unit_visible)
        self.saved_chart_visibility[unit] = unit_visible
        self._schedule_recalculate()

    def _set_all_chart_visibility(self, visible: bool) -> None:
        for unit, variable in self.chart_visibility_vars.items():
            variable.set(visible)
            self.saved_chart_visibility[unit] = visible
        for key, variable in self.series_visibility_vars.items():
            variable.set(visible)
            self.saved_series_visibility[key] = visible
        self._schedule_recalculate()

    def _chart_legend_visibility_changed(self) -> None:
        self._apply_chart_legend_visibility()
        self.chart_canvas.draw_idle()

    def _apply_chart_legend_visibility(self) -> None:
        visible = self.show_chart_legends_var.get()
        for axis in self.figure.axes:
            legend = axis.get_legend()
            if legend is not None:
                legend.set_visible(visible)

    def _schedule_recalculate(self) -> None:
        if self._recalculate_after_id is not None:
            self.after_cancel(self._recalculate_after_id)
        self._recalculate_after_id = self.after(60, self._refresh_analysis)

    def _slider_window(self) -> tuple[datetime, datetime] | None:
        if self.last_request is None:
            return None
        return (
            slider_position_to_time(
                self.last_request.start,
                self.last_request.end,
                self.slider_start_var.get(),
                maximum=SLIDER_MAXIMUM,
            ),
            slider_position_to_time(
                self.last_request.start,
                self.last_request.end,
                self.slider_end_var.get(),
                maximum=SLIDER_MAXIMUM,
            ),
        )

    def _refresh_analysis(self, *, redraw_chart: bool = True) -> None:
        self._recalculate_after_id = None
        window = self._slider_window()
        if window is None:
            return
        window_start, window_end = window
        reference = self._reference_marker()
        metrics = calculate_metrics_from_series(
            self.series_cache,
            self.chart_identities,
            window_start,
            window_end,
            reference_time=reference.time if reference else None,
        )
        self.slider_start_label_var.set(
            f"Start: {window_start:%Y-%m-%d %H:%M}"
        )
        self.slider_end_label_var.set(f"End: {window_end:%Y-%m-%d %H:%M}")
        if reference is None:
            self.window_summary_var.set(
                f"Window {_fmt_duration(window_end - window_start)} | "
                "No before/after reference selected"
            )
        else:
            before = (
                reference.time - window_start
                if window_start <= reference.time
                else timedelta(0)
            )
            after = (
                window_end - reference.time
                if reference.time <= window_end
                else timedelta(0)
            )
            self.window_summary_var.set(
                f"Reference: {reference.label} at "
                f"{reference.time:%Y-%m-%d %H:%M} | "
                f"before {_fmt_duration(before)} | "
                f"after to slider endpoint {_fmt_duration(after)}"
            )
        self.metrics_tree.delete(*self.metrics_tree.get_children())
        for metric in metrics:
            self.metrics_tree.insert(
                "",
                "end",
                values=(
                    metric.identity.tag,
                    metric.identity.units or "Value",
                    f"{metric.samples:,}",
                    _fmt_number(metric.median),
                    _fmt_number(metric.before_median),
                    _fmt_number(metric.after_median),
                    _fmt_number(metric.median_shift),
                    (
                        f"{metric.median_shift_percent:+.2f}%"
                        if metric.median_shift_percent is not None
                        else "-"
                    ),
                    _fmt_number(metric.trend_per_hour),
                    _fmt_number(metric.endpoint_value),
                    _fmt_duration(metric.elapsed_to_endpoint),
                    _fmt_duration(metric.longest_gap),
                ),
            )
        if redraw_chart:
            self._draw_chart(window_start, window_end, reference)

    def _show_empty_chart(self, message: str) -> None:
        self._cancel_chart_xlim_sync()
        self._disconnect_chart_xlim_callbacks()
        self.figure.clear()
        axis = self.figure.add_subplot(111)
        axis.set_axis_off()
        axis.text(
            0.5,
            0.5,
            message,
            ha="center",
            va="center",
            color="#52616D",
            transform=axis.transAxes,
        )
        if hasattr(self, "chart_toolbar"):
            self.chart_toolbar.update()
        self.chart_canvas.draw_idle()

    def _disconnect_chart_xlim_callbacks(self) -> None:
        for axis, callback_id in self._chart_xlim_callbacks:
            try:
                axis.callbacks.disconnect(callback_id)
            except (AttributeError, KeyError):
                pass
        self._chart_xlim_callbacks.clear()

    def _connect_chart_xlim_callbacks(self, axes) -> None:
        self._disconnect_chart_xlim_callbacks()
        for axis in axes:
            callback_id = axis.callbacks.connect(
                "xlim_changed",
                self._chart_xlim_changed,
            )
            self._chart_xlim_callbacks.append((axis, callback_id))

    def _chart_xlim_changed(self, axis) -> None:
        if self._syncing_chart_window or self.last_request is None:
            return
        try:
            left, right = axis.get_xlim()
        except (AttributeError, TypeError, ValueError):
            return
        self._pending_chart_xlim = (float(left), float(right))
        if self._chart_xlim_after_id is not None:
            try:
                self.after_cancel(self._chart_xlim_after_id)
            except tk.TclError:
                pass
        self._chart_xlim_after_id = self.after(
            140,
            self._apply_chart_xlim_to_sliders,
        )

    def _cancel_chart_xlim_sync(self) -> None:
        if self._chart_xlim_after_id is not None:
            try:
                self.after_cancel(self._chart_xlim_after_id)
            except tk.TclError:
                pass
            self._chart_xlim_after_id = None
        self._pending_chart_xlim = None

    def _chart_xlim_slider_positions(
        self,
        left: float,
        right: float,
    ) -> tuple[float, float] | None:
        if self.last_request is None:
            return None
        full_start = float(date2num(self.last_request.start))
        full_end = float(date2num(self.last_request.end))
        span = full_end - full_start
        if span <= 0:
            return None
        lower, upper = sorted((float(left), float(right)))
        start_position = (
            (lower - full_start) / span * SLIDER_MAXIMUM
        )
        end_position = (
            (upper - full_start) / span * SLIDER_MAXIMUM
        )
        start_position = min(
            SLIDER_MAXIMUM,
            max(0.0, start_position),
        )
        end_position = min(
            SLIDER_MAXIMUM,
            max(0.0, end_position),
        )
        minimum_gap = 1.0
        if end_position - start_position < minimum_gap:
            midpoint = (start_position + end_position) / 2
            start_position = max(0.0, midpoint - minimum_gap / 2)
            end_position = min(
                SLIDER_MAXIMUM,
                start_position + minimum_gap,
            )
            start_position = max(
                0.0,
                end_position - minimum_gap,
            )
        return start_position, end_position

    def _apply_chart_xlim_to_sliders(self) -> None:
        self._chart_xlim_after_id = None
        pending = self._pending_chart_xlim
        self._pending_chart_xlim = None
        if pending is None:
            return
        positions = self._chart_xlim_slider_positions(*pending)
        if positions is None:
            return
        start_position, end_position = positions
        if (
            abs(self.slider_start_var.get() - start_position) < 0.01
            and abs(self.slider_end_var.get() - end_position) < 0.01
        ):
            return
        if self._recalculate_after_id is not None:
            try:
                self.after_cancel(self._recalculate_after_id)
            except tk.TclError:
                pass
            self._recalculate_after_id = None
        self._syncing_chart_window = True
        try:
            self.slider_start_var.set(start_position)
            self.slider_end_var.set(end_position)
            window = self._slider_window()
            if window is not None and self.figure.axes:
                normalized = tuple(float(date2num(value)) for value in window)
                current = self.figure.axes[-1].get_xlim()
                if any(
                    abs(current_value - normalized_value) > 1e-9
                    for current_value, normalized_value in zip(
                        current,
                        normalized,
                    )
                ):
                    self.figure.axes[-1].set_xlim(*normalized)
                    self.chart_canvas.draw_idle()
        finally:
            self._syncing_chart_window = False
        self._refresh_analysis(redraw_chart=False)

    def _draw_chart(
        self,
        window_start: datetime,
        window_end: datetime,
        reference: AnalysisMarker | None,
    ) -> None:
        self._cancel_chart_xlim_sync()
        self._disconnect_chart_xlim_callbacks()
        groups: dict[str, list[TagIdentity]] = {}
        for identity in self.chart_identities:
            unit = identity.units.strip() or "Value"
            unit_visibility = self.chart_visibility_vars.get(unit)
            series_visibility = self.series_visibility_vars.get(identity.key)
            if (
                unit_visibility is not None
                and not unit_visibility.get()
            ) or (
                series_visibility is not None
                and not series_visibility.get()
            ):
                continue
            points = self.series_cache.get(identity.key, ())
            if any(window_start <= timestamp <= window_end for timestamp, _ in points):
                groups.setdefault(unit, []).append(identity)
        if not groups:
            any_series_visible = any(
                self.chart_visibility_vars[
                    identity.units.strip() or "Value"
                ].get()
                and self.series_visibility_vars[identity.key].get()
                for identity in self.chart_identities
                if (identity.units.strip() or "Value")
                in self.chart_visibility_vars
                and identity.key in self.series_visibility_vars
            )
            if self.chart_identities and not any_series_visible:
                self._show_empty_chart(
                    "All chart series are hidden. Select a line above to show it."
                )
            else:
                self._show_empty_chart(
                    "No valid numeric samples in the slider window."
                )
            return
        self.figure.clear()
        axes_value = self.figure.subplots(
            nrows=len(groups),
            ncols=1,
            sharex=True,
            squeeze=False,
        )
        axes = [row[0] for row in axes_value]
        colors = (
            "#1F77B4",
            "#FF7F0E",
            "#2CA02C",
            "#D62728",
            "#9467BD",
            "#17BECF",
            "#8C564B",
            "#E377C2",
        )
        show_rolling_average = self.show_rolling_average_var.get()
        connect_discontinuities = self.connect_discontinuities_var.get()
        rolling_window = self._rolling_average_window() or 15
        for axis, (units, identities) in zip(axes, groups.items()):
            for identity_index, identity in enumerate(identities):
                points = [
                    point
                    for point in self.series_cache.get(identity.key, ())
                    if window_start <= point[0] <= window_end
                ]
                segments = (
                    (tuple(points),)
                    if connect_discontinuities
                    else split_discontinuous_points(points)
                )
                if not segments:
                    continue
                color = colors[identity_index % len(colors)]
                raw_label = (
                    f"{identity.tag} raw"
                    if show_rolling_average
                    else identity.tag
                )
                for segment_index, segment in enumerate(segments):
                    segment_limit = max(
                        2,
                        round(
                            CHART_POINTS_PER_SERIES
                            * len(segment)
                            / len(points)
                        ),
                    )
                    visible = (
                        minmax_downsample(segment, segment_limit)
                        if len(segment) > segment_limit
                        else segment
                    )
                    raw_line = axis.plot(
                        [point[0] for point in visible],
                        [point[1] for point in visible],
                        linewidth=0.8 if show_rolling_average else 1.5,
                        alpha=0.25 if show_rolling_average else 0.95,
                        color=color,
                        drawstyle=(
                            "steps-post"
                            if identity.source_kind == "historian"
                            and historian_map_is_discrete(identity.map_name)
                            else "default"
                        ),
                        label=(
                            raw_label
                            if segment_index == 0
                            else "_nolegend_"
                        ),
                    )[0]
                    raw_line.set_gid(f"{identity.display} | raw")
                if show_rolling_average:
                    trend_label = (
                        f"{identity.tag} "
                        f"({rolling_window}-sample rolling average)"
                    )
                    for segment_index, segment in enumerate(segments):
                        averaged = rolling_average(segment, rolling_window)
                        segment_limit = max(
                            2,
                            round(
                                CHART_POINTS_PER_SERIES
                                * len(segment)
                                / len(points)
                            ),
                        )
                        averaged_visible = (
                            minmax_downsample(averaged, segment_limit)
                            if len(averaged) > segment_limit
                            else averaged
                        )
                        trend_line = axis.plot(
                            [point[0] for point in averaged_visible],
                            [point[1] for point in averaged_visible],
                            linewidth=2.0,
                            alpha=1.0,
                            color=color,
                            label=(
                                trend_label
                                if segment_index == 0
                                else "_nolegend_"
                            ),
                        )[0]
                        trend_line.set_gid(
                            f"{identity.display} | {rolling_window}-sample "
                            "trailing average"
                        )
            if (
                reference is not None
                and window_start < reference.time < window_end
            ):
                axis.axvspan(
                    window_start,
                    reference.time,
                    color="#2563EB",
                    alpha=0.045,
                )
                axis.axvspan(
                    reference.time,
                    window_end,
                    color="#16A34A",
                    alpha=0.045,
                )
            for marker_index, marker in enumerate(self.markers):
                if not window_start <= marker.time <= window_end:
                    continue
                is_reference = marker_index == self.reference_marker_index
                axis.axvline(
                    marker.time,
                    color=MARKER_COLORS[marker_index % len(MARKER_COLORS)],
                    linestyle="-" if is_reference else "--",
                    linewidth=2.0 if is_reference else 1.2,
                    alpha=0.9,
                    label=(
                        f"{marker.label} (reference)"
                        if is_reference
                        else marker.label
                    ),
                )
            axis.set_ylabel(units)
            axis.grid(True, alpha=0.25)
            axis.legend(loc="best", fontsize=8)
        self._apply_chart_legend_visibility()
        axes[0].set_title("Selected tag trends and event points")
        axes[-1].set_xlabel("Time")
        axes[-1].set_xlim(window_start, window_end)
        locator = AutoDateLocator()
        axes[-1].xaxis.set_major_locator(locator)
        axes[-1].xaxis.set_major_formatter(ConciseDateFormatter(locator))
        self.figure.tight_layout()
        self.chart_toolbar.update()
        self._connect_chart_xlim_callbacks(axes)
        self.chart_canvas.draw_idle()

    @staticmethod
    def _marker_plot_identity(
        index: int,
        marker: AnalysisMarker,
    ) -> TagIdentity:
        return TagIdentity(
            tag=f"Event: {marker.label}",
            server="MANUAL",
            map_name=f"MARKER_{index:03d}",
            units="event",
            source_kind="formula",
            import_id=f"marker-{index}",
        )

    def _marker_plot_data(
        self,
        *,
        included_only: bool = False,
    ) -> tuple[tuple[TagIdentity, ...], tuple[tuple[object, ...], ...]]:
        identities: list[TagIdentity] = []
        rows: list[tuple[object, ...]] = []
        for index, marker in enumerate(self.markers):
            if included_only and not marker.include_in_excel:
                continue
            identity = self._marker_plot_identity(index, marker)
            identities.append(identity)
            rows.append(
                (
                    marker.time,
                    identity.tag,
                    1.0,
                    identity.units,
                    "",
                    "Tag-analysis reference point",
                    identity.server,
                    identity.map_name,
                    marker.time,
                )
            )
        return tuple(identities), tuple(rows)

    def _export_to_excel(self) -> None:
        if self._busy or self.last_request is None or self.last_summary is None:
            return
        base_rows = tuple(self.raw_rows)
        u_value_rows = calculate_configured_u_rows(
            self.u_value_equipment_ids,
            base_rows,
        )
        marker_tags, marker_rows = self._marker_plot_data(included_only=True)
        export_rows = len(base_rows) + len(u_value_rows) + len(marker_rows)
        if export_rows > MAX_EXCEL_EXPORT_ROWS:
            messagebox.showwarning(
                "Excel export",
                f"The result has {export_rows:,} rows. Narrow it to "
                f"{MAX_EXCEL_EXPORT_ROWS:,} rows or fewer.",
                parent=self,
            )
            return
        matching_timestamps = {
            row[0]
            for row in (*base_rows, *u_value_rows, *marker_rows)
            if row and isinstance(row[0], datetime)
        }
        if len(matching_timestamps) > EXCEL_DATA_ROWS_PER_SHEET:
            messagebox.showwarning(
                "Excel export",
                f"The result has {len(matching_timestamps):,} matching "
                "timestamps. Narrow it to "
                f"{EXCEL_DATA_ROWS_PER_SHEET:,} timestamps or fewer for "
                "Excel's Wide Data sheet.",
                parent=self,
            )
            return
        destination = filedialog.asksaveasfilename(
            parent=self,
            title="Export Tag Analysis results",
            defaultextension=".xlsx",
            filetypes=[("Excel workbook", "*.xlsx")],
            initialfile=(
                f"LENZ_Tag_Analysis_{datetime.now():%Y%m%d_%H%M%S}.xlsx"
            ),
        )
        if not destination:
            return
        request = self.last_request
        summary = self.last_summary
        plot_tags = (*self.custom_excel_tags, *marker_tags)
        excel_options = self.custom_excel_options
        formula_definitions = tuple(self.formulas)
        u_value_tags = configured_u_identities(self.u_value_equipment_ids)
        series_styles = dict(self.series_styles)
        for marker_tag in marker_tags:
            series_styles[marker_tag.key] = PLOT_STYLE_VERTICAL

        def progress(rows: int) -> None:
            self.after(
                0,
                lambda: self.status_var.set(
                    f"Exporting Excel… {rows:,} of {export_rows:,} rows"
                ),
            )

        def export() -> int:
            return export_to_excel(
                self.repository,
                request,
                summary,
                Path(destination),
                progress,
                plot_tags=plot_tags,
                excel_options=excel_options,
                formula_definitions=formula_definitions,
                additional_tags=(*u_value_tags, *marker_tags),
                additional_rows=(*u_value_rows, *marker_rows),
                base_rows=base_rows,
                series_styles=series_styles,
            )

        self._set_busy(True, "Exporting Tag Analysis workbook…")
        self._background(
            export,
            lambda rows: self._excel_export_complete(destination, rows),
        )

    def _excel_export_complete(self, destination: str, rows: int) -> None:
        self._set_busy(False, f"Exported {rows:,} rows to {destination}")
        messagebox.showinfo(
            "Tag analysis",
            f"Excel export complete:\n{destination}",
            parent=self,
        )

    def _open_custom_charts(self) -> None:
        window = self._slider_window()
        if window is None or not self.display_rows:
            return
        if (
            self.custom_plot_window is not None
            and self.custom_plot_window.winfo_exists()
        ):
            self.custom_plot_window.deiconify()
            self.custom_plot_window.lift()
            return
        marker_tags, marker_rows = self._marker_plot_data()
        included_marker_tags = tuple(
            tag
            for tag, marker in zip(marker_tags, self.markers)
            if marker.include_in_excel
        )
        all_tags = (*self.chart_identities, *marker_tags)
        selected_keys = {tag.key for tag in self.custom_plot_tags}
        selected = tuple(
            tag
            for tag in all_tags
            if tag.key in selected_keys or tag in marker_tags
        )
        styles = dict(self.series_styles)
        for tag in marker_tags:
            styles[tag.key] = PLOT_STYLE_VERTICAL
        self.custom_plot_options = replace(
            self.custom_plot_options,
            show_rolling_average=self.show_rolling_average_var.get(),
            rolling_average_samples=self._rolling_average_window() or 15,
            connect_discontinuities=self.connect_discontinuities_var.get(),
        )
        try:
            self.custom_plot_window = PlotDialog(
                self,
                rows=(*self.display_rows, *marker_rows),
                tags=all_tags,
                selected_tags=selected,
                chart_mode=self.custom_plot_mode,
                on_selection_changed=self._set_custom_plot_tags,
                on_mode_changed=self._set_custom_plot_mode,
                python_options=self.custom_plot_options,
                excel_selected_tags=(
                    *self.custom_excel_tags,
                    *included_marker_tags,
                ),
                excel_options=self.custom_excel_options,
                on_python_options_changed=self._set_custom_plot_options,
                on_excel_selection_changed=self._set_custom_excel_tags,
                on_excel_options_changed=self._set_custom_excel_options,
                series_styles=styles,
                on_series_styles_changed=self._set_series_styles,
                range_start=window[0],
                range_end=window[1],
            )
        except Exception as exc:
            self.custom_plot_window = None
            messagebox.showerror(
                "Tag analysis chart",
                str(exc),
                parent=self,
            )

    def _set_custom_plot_tags(
        self,
        tags: tuple[TagIdentity, ...],
    ) -> None:
        self.custom_plot_tags = tuple(
            tag for tag in tags if not tag.map_name.startswith("MARKER_")
        )

    def _set_custom_plot_mode(self, mode: str) -> None:
        self.custom_plot_mode = mode

    def _set_custom_plot_options(self, options: PythonPlotOptions) -> None:
        self.custom_plot_options = options
        self.show_rolling_average_var.set(options.show_rolling_average)
        self.rolling_average_samples_var.set(
            options.rolling_average_samples
        )
        self.connect_discontinuities_var.set(
            options.connect_discontinuities
        )
        self._schedule_recalculate()

    def _set_custom_excel_tags(
        self,
        tags: tuple[TagIdentity, ...],
    ) -> None:
        marker_tags = tuple(
            self._marker_plot_identity(index, marker)
            for index, marker in enumerate(self.markers)
        )
        marker_keys = {tag.key for tag in marker_tags}
        selected_keys = {tag.key for tag in tags}
        self.custom_excel_tags = tuple(
            tag for tag in tags if tag.key not in marker_keys
        )
        self.markers = [
            AnalysisMarker(
                marker.label,
                marker.time,
                marker_tag.key in selected_keys,
            )
            for marker, marker_tag in zip(self.markers, marker_tags)
        ]

    def _set_custom_excel_options(self, options: ExcelPlotOptions) -> None:
        self.custom_excel_options = options

    def _set_series_styles(
        self,
        styles: dict[tuple[str, str, str], str],
    ) -> None:
        for key, style in styles.items():
            if key[1].startswith("MARKER_"):
                continue
            self.series_styles[key] = normalize_plot_style(style)

    def _close_custom_plot(self) -> None:
        if self.custom_plot_window is None:
            return
        try:
            if self.custom_plot_window.winfo_exists():
                self.custom_plot_window.destroy()
        except tk.TclError:
            pass
        self.custom_plot_window = None

    def _on_close(self) -> None:
        if self._busy:
            messagebox.showwarning(
                "Tag analysis",
                "Wait for the current historian read to finish before closing.",
                parent=self._dialog_parent(),
            )
            return
        self._finish_close()

    def _finish_close(self) -> None:
        self.shutdown()
        self.destroy()

    def shutdown(self) -> None:
        """Release Event Analysis resources without destroying the shared root."""
        if self._shutdown_complete:
            return
        self._shutdown_complete = True
        if self._load_source_after_id is not None:
            try:
                self.after_cancel(self._load_source_after_id)
            except tk.TclError:
                pass
            self._load_source_after_id = None
        if self._filter_after_id is not None:
            self.after_cancel(self._filter_after_id)
            self._filter_after_id = None
        if self._recalculate_after_id is not None:
            self.after_cancel(self._recalculate_after_id)
            self._recalculate_after_id = None
        self._cancel_chart_xlim_sync()
        self._disconnect_chart_xlim_callbacks()
        for sequence, binding_id in self._page_wheel_bindings:
            try:
                self.unbind(sequence, binding_id)
            except tk.TclError:
                pass
        self._page_wheel_bindings.clear()
        self._close_custom_plot()
        idle_draw_id = getattr(self.chart_canvas, "_idle_draw_id", None)
        if idle_draw_id is not None:
            try:
                self.chart_canvas.get_tk_widget().after_cancel(idle_draw_id)
            except tk.TclError:
                pass
            self.chart_canvas._idle_draw_id = None
        self.repository.close()


class TagAnalysisView(_TagAnalysisMixin, ttk.Frame):
    """Event Analysis page hosted inside the main LENZ window."""

    def __init__(
        self,
        master: tk.Misc,
        *,
        on_explore: Callable[[TagAnalysisConfig], None],
        initial_config: TagAnalysisConfig,
        source: SourceSpec,
        imports: Sequence[TransientImport] = (),
    ) -> None:
        ttk.Frame.__init__(self, master)
        self._initialize_tag_analysis(
            on_explore=on_explore,
            initial_config=initial_config,
            source=source,
            imports=imports,
        )


class TagAnalysisApp(_TagAnalysisMixin, APP_BASE):
    """Standalone compatibility host for Event Analysis tests and scripts."""

    def __init__(self) -> None:
        apply_lenz_windows_identity()
        APP_BASE.__init__(self)
        self.title("LENZ — Event Analysis")
        set_preferred_window_size(self, 1320, 940)
        self.minsize(600, 420)
        self._initialize_tag_analysis()
        self.protocol("WM_DELETE_WINDOW", self._on_close)


def main() -> None:
    # Legacy entry point now opens the combined Explore workflow.
    from lenz.app import LENZApp

    LENZApp().mainloop()


if __name__ == "__main__":
    main()
