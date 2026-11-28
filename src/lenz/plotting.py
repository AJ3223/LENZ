from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import math
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .chart_interaction import HOVER_HELP, MatplotlibValueInspector
from .models import TagIdentity, historian_map_is_discrete
from .trend_controls import rolling_average_values
from .ui_layout import (
    ScrollablePage,
    build_workspace_header,
    configure_lenz_theme,
)
from .formulas import (
    PLOT_STYLE_LABELS,
    PLOT_STYLE_LINE,
    PLOT_STYLE_POINTS,
    PLOT_STYLE_VERTICAL,
    normalize_plot_style,
)


CHART_MODE_SEPARATE = "separate"
CHART_MODE_PAIRED = "paired"
CHART_MODE_INDEXED = "indexed"
# Kept as a source-compatible name for older integrations. The overloaded
# multi-axis implementation was intentionally replaced with paired panels.
CHART_MODE_COMBINED = CHART_MODE_PAIRED
CHART_MODES = {CHART_MODE_SEPARATE, CHART_MODE_PAIRED, CHART_MODE_INDEXED}
EXCEL_LAYOUT_SEPARATE = "separate"
EXCEL_LAYOUT_PAIRED = "paired"
EXCEL_LAYOUT_INDEXED = "indexed"
EXCEL_LAYOUTS = {
    EXCEL_LAYOUT_SEPARATE,
    EXCEL_LAYOUT_PAIRED,
    EXCEL_LAYOUT_INDEXED,
}
MAX_PLOT_VARIABLES = 12
MAX_PLOT_UNITS = 4
EXCEL_SERIES_PER_CHART = 12
EXCEL_CHART_MIN_POINTS = 500
EXCEL_CHART_MAX_POINTS = 32_000
EXCEL_CHART_DEFAULT_POINTS = 8_000
MAX_VISIBLE_EVENT_LABELS = 24
_PALETTES = {
    "Engineering": (
        "#1F77B4",
        "#FF7F0E",
        "#2CA02C",
        "#D62728",
        "#9467BD",
        "#8C564B",
        "#E377C2",
        "#7F7F7F",
        "#BCBD22",
        "#17BECF",
        "#264653",
        "#E76F51",
    ),
    "Colorblind": (
        "#0072B2",
        "#E69F00",
        "#009E73",
        "#D55E00",
        "#CC79A7",
        "#56B4E9",
        "#F0E442",
        "#000000",
    ),
    "High contrast": (
        "#003F5C",
        "#BC5090",
        "#FFA600",
        "#2F4B7C",
        "#F95D6A",
        "#665191",
        "#FF7C43",
        "#1B998B",
    ),
}
_LINE_STYLES = ("-", "--", "-.", ":")
_MARKERS = {
    "None": None,
    "Circle": "o",
    "Point": ".",
    "Square": "s",
}
_LEGEND_LOCATIONS = {
    "Best": "best",
    "Bottom": "lower center",
    "Right": "center right",
    "Top": "upper center",
    "Left": "center left",
    "None": "none",
}
_EXCEL_LEGENDS = ("Bottom", "Right", "Top", "Left", "None")


@dataclass(frozen=True)
class PythonPlotOptions:
    chart_mode: str = CHART_MODE_SEPARATE
    x_start: float = 0.0
    x_end: float = 1.0
    title: str = "Matching data over time"
    x_label: str = "Time"
    line_width: float = 1.5
    marker: str = "None"
    legend: str = "Best"
    show_grid: bool = True
    palette: str = "Engineering"
    vary_line_styles: bool = False
    export_dpi: int = 180
    transparent_background: bool = False
    connect_discontinuities: bool = False
    show_rolling_average: bool = False
    rolling_average_samples: int = 15


@dataclass(frozen=True)
class ExcelPlotOptions:
    layout: str = EXCEL_LAYOUT_PAIRED
    x_start: float = 0.0
    x_end: float = 1.0
    title_prefix: str = ""
    x_label: str = "Time"
    line_width: float = 1.75
    legend: str = "Bottom"
    show_grid: bool = True
    chart_width: float = 23.0
    chart_height: float = 12.5
    primary_unit: str = "Auto"
    secondary_unit: str = "Auto"
    marker: str = "None"
    palette: str = "Engineering"
    vary_line_styles: bool = False
    point_budget: int = EXCEL_CHART_DEFAULT_POINTS
    include_raw_data: bool = False


@dataclass(frozen=True)
class ExcelChartGroup:
    title: str
    primary_unit: str
    primary_tags: tuple[TagIdentity, ...]
    secondary_unit: str | None = None
    secondary_tags: tuple[TagIdentity, ...] = ()


def group_tags_by_unit(
    tags: Sequence[TagIdentity],
) -> dict[str, list[TagIdentity]]:
    """Group tags by display unit while preserving the user's tag order."""
    groups: dict[str, list[TagIdentity]] = {}
    for tag in tags:
        groups.setdefault(tag.units.strip() or "Value", []).append(tag)
    return groups


def limit_plot_tags(
    tags: Sequence[TagIdentity],
) -> tuple[tuple[TagIdentity, ...], int]:
    """Keep an interactive Python plot readable and bounded."""
    selected: list[TagIdentity] = []
    units: set[str] = set()
    omitted = 0
    for tag in tags:
        unit = (tag.units.strip() or "Value") if tag.numeric else ""
        if (
            len(selected) >= MAX_PLOT_VARIABLES
            or (
                tag.numeric
                and unit not in units
                and len(units) >= MAX_PLOT_UNITS
            )
        ):
            omitted += 1
            continue
        selected.append(tag)
        if tag.numeric:
            units.add(unit)
    return tuple(selected), omitted


def plot_series(
    rows: Sequence[Sequence[object]],
    tags: Sequence[TagIdentity],
    *,
    condition_ranges: Sequence[tuple[datetime, datetime]] = (),
) -> dict[tuple[str, str, str], tuple[list[datetime], list[float]]]:
    """Convert long-format rows into selected numeric time-series data."""
    selected_by_key = {tag.key: tag for tag in tags if tag.numeric}
    wanted = set(selected_by_key)
    output: dict[tuple[str, str, str], tuple[list[datetime], list[float]]] = {
        tag.key: ([], []) for tag in tags if tag.numeric
    }
    normalized_ranges = tuple(sorted(condition_ranges))
    range_starts = tuple(item[0] for item in normalized_ranges)
    previous_range_by_key: dict[tuple[str, str, str], int | None] = {}
    for row in rows:
        if len(row) < 8:
            continue
        key = (str(row[6]), str(row[7]), str(row[1]))
        if key not in wanted or not isinstance(row[0], datetime):
            continue
        try:
            value = float(row[2])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        identity = selected_by_key[key]
        timestamp = row[0]
        if (
            identity.source_kind == "historian"
            and historian_map_is_discrete(identity.map_name)
            and len(row) > 8
            and isinstance(row[8], datetime)
        ):
            timestamp = row[8]
        times, values = output[key]
        if normalized_ranges:
            range_index = bisect_right(range_starts, row[0]) - 1
            if (
                range_index < 0
                or row[0] > normalized_ranges[range_index][1]
            ):
                range_index = None
            previous_range = previous_range_by_key.get(key)
            if times and range_index != previous_range:
                times.append(timestamp)
                values.append(float("nan"))
            previous_range_by_key[key] = range_index
        times.append(timestamp)
        values.append(value)
    return output


def plot_events(
    rows: Sequence[Sequence[object]],
    tags: Sequence[TagIdentity],
) -> dict[tuple[str, str, str], tuple[list[datetime], list[str]]]:
    """Convert long-format rows into timestamped labels for text fields."""
    wanted = {tag.key for tag in tags if not tag.numeric}
    output: dict[tuple[str, str, str], tuple[list[datetime], list[str]]] = {
        tag.key: ([], []) for tag in tags if not tag.numeric
    }
    for row in rows:
        if len(row) < 8:
            continue
        key = (str(row[6]), str(row[7]), str(row[1]))
        if key not in wanted or not isinstance(row[0], datetime):
            continue
        value = str(row[2] if row[2] is not None else "").strip()
        if not value:
            continue
        times, values = output[key]
        times.append(row[0])
        values.append(value)
    return output


def normalized_fraction_range(start: float, end: float) -> tuple[float, float]:
    start = min(1.0, max(0.0, float(start)))
    end = min(1.0, max(0.0, float(end)))
    if end < start:
        start, end = end, start
    if end - start < 0.01:
        end = min(1.0, start + 0.01)
        start = max(0.0, end - 0.01)
    return start, end


def normalized_chart_mode(value: str) -> str:
    """Translate retired settings and reject unknown chart modes safely."""
    if value == "combined":
        return CHART_MODE_PAIRED
    return value if value in CHART_MODES else CHART_MODE_SEPARATE


def palette_colors(name: str) -> tuple[str, ...]:
    return _PALETTES.get(name, _PALETTES["Engineering"])


def line_style(index: int, vary: bool) -> str:
    return _LINE_STYLES[index % len(_LINE_STYLES)] if vary else "-"


def indexed_values(values: Sequence[float]) -> tuple[list[float], float | None]:
    """Return values indexed to the first finite, non-zero visible value."""
    baseline = next(
        (float(value) for value in values if math.isfinite(value) and value != 0),
        None,
    )
    if baseline is None:
        return [0.0 for _value in values], None
    return [float(value) / baseline * 100.0 for value in values], baseline


def fraction_index_range(
    count: int,
    start: float,
    end: float,
) -> tuple[int, int]:
    """Return inclusive zero-based bounds for a fractional row window."""
    if count < 1:
        return 0, -1
    start, end = normalized_fraction_range(start, end)
    last = count - 1
    return (
        min(last, max(0, math.floor(last * start))),
        min(last, max(0, math.ceil(last * end))),
    )


def _time_bounds(
    series: dict[tuple[str, str, str], tuple[list[datetime], list[float]]],
    start: float,
    end: float,
    domain_start: datetime | None = None,
    domain_end: datetime | None = None,
) -> tuple[datetime, datetime] | None:
    if (
        domain_start is not None
        and domain_end is not None
        and domain_start <= domain_end
    ):
        minimum = domain_start
        maximum = domain_end
    else:
        timestamps = [
            value
            for times, _values in series.values()
            for value in times
        ]
        if not timestamps:
            return None
        minimum = min(timestamps)
        maximum = max(timestamps)
    start, end = normalized_fraction_range(start, end)
    if minimum == maximum:
        return minimum - timedelta(seconds=30), maximum + timedelta(seconds=30)
    span = maximum - minimum
    return minimum + span * start, minimum + span * end


def _ordered_unit_groups(
    tags: Sequence[TagIdentity],
    primary_unit: str,
    secondary_unit: str,
) -> list[tuple[str, list[TagIdentity]]]:
    groups = list(group_tags_by_unit(tags).items())
    preferred: list[str] = []
    for value in (primary_unit, secondary_unit):
        if value != "Auto" and value not in preferred:
            preferred.append(value)
    return sorted(
        groups,
        key=lambda item: (
            preferred.index(item[0]) if item[0] in preferred else len(preferred),
            next(
                index
                for index, candidate in enumerate(groups)
                if candidate[0] == item[0]
            ),
        ),
    )


def excel_chart_groups(
    tags: Sequence[TagIdentity],
    options: ExcelPlotOptions,
    series_styles: Mapping[tuple[str, str, str], str] | None = None,
) -> tuple[ExcelChartGroup, ...]:
    """Build the exact one/two-axis chart groups used by preview and export."""
    selected = tuple(tag for tag in tags if tag.numeric)
    if not selected:
        return ()
    styles = series_styles or {}
    event_tags = tuple(
        tag
        for tag in selected
        if normalize_plot_style(styles.get(tag.key, PLOT_STYLE_LINE))
        == PLOT_STYLE_VERTICAL
    )
    regular_tags = tuple(tag for tag in selected if tag not in event_tags)
    # With regular variables present, event series are overlays and therefore
    # do not create their own unit panel or consume a secondary axis.
    grouped_tags = regular_tags or selected
    groups = _ordered_unit_groups(
        grouped_tags,
        options.primary_unit,
        options.secondary_unit,
    )
    prefix = options.title_prefix.strip()

    def chart_title(core: str) -> str:
        return f"{prefix}: {core}" if prefix else core

    def with_event_overlays(
        chart_groups: Sequence[ExcelChartGroup],
    ) -> tuple[ExcelChartGroup, ...]:
        if not event_tags or not regular_tags:
            return tuple(chart_groups)
        return tuple(
            replace(
                group,
                primary_tags=(*group.primary_tags, *event_tags),
            )
            for group in chart_groups
        )

    output: list[ExcelChartGroup] = []
    if options.layout == EXCEL_LAYOUT_INDEXED:
        for start in range(0, len(grouped_tags), EXCEL_SERIES_PER_CHART):
            chunk = tuple(grouped_tags[start : start + EXCEL_SERIES_PER_CHART])
            suffix = (
                f" {start // EXCEL_SERIES_PER_CHART + 1}"
                if len(grouped_tags) > EXCEL_SERIES_PER_CHART
                else ""
            )
            output.append(
                ExcelChartGroup(
                    title=chart_title(f"Indexed trends{suffix}"),
                    primary_unit="Index (first visible value = 100)",
                    primary_tags=chunk,
                )
            )
        return with_event_overlays(output)
    if options.layout == EXCEL_LAYOUT_SEPARATE:
        for unit, unit_tags in groups:
            for start in range(0, len(unit_tags), EXCEL_SERIES_PER_CHART):
                chunk = tuple(
                    unit_tags[start : start + EXCEL_SERIES_PER_CHART]
                )
                suffix = (
                    f" {start // EXCEL_SERIES_PER_CHART + 1}"
                    if len(unit_tags) > EXCEL_SERIES_PER_CHART
                    else ""
                )
                output.append(
                    ExcelChartGroup(
                        title=chart_title(f"{unit}{suffix}"),
                        primary_unit=unit,
                        primary_tags=chunk,
                    )
                )
        return with_event_overlays(output)

    for pair_start in range(0, len(groups), 2):
        primary_unit, primary_tags = groups[pair_start]
        if pair_start + 1 < len(groups):
            secondary_unit, secondary_tags = groups[pair_start + 1]
        else:
            secondary_unit, secondary_tags = None, []
        primary_cursor = 0
        secondary_cursor = 0
        chunk_index = 0
        while (
            primary_cursor < len(primary_tags)
            or secondary_cursor < len(secondary_tags)
        ):
            if secondary_tags:
                primary_take = min(
                    6,
                    len(primary_tags) - primary_cursor,
                )
                secondary_take = min(
                    EXCEL_SERIES_PER_CHART - primary_take,
                    len(secondary_tags) - secondary_cursor,
                )
                if primary_take == 0:
                    secondary_take = min(
                        EXCEL_SERIES_PER_CHART,
                        len(secondary_tags) - secondary_cursor,
                    )
            else:
                primary_take = min(
                    EXCEL_SERIES_PER_CHART,
                    len(primary_tags) - primary_cursor,
                )
                secondary_take = 0
            chart_primary = tuple(
                primary_tags[
                    primary_cursor : primary_cursor + primary_take
                ]
            )
            chart_secondary = tuple(
                secondary_tags[
                    secondary_cursor : secondary_cursor + secondary_take
                ]
            )
            primary_cursor += primary_take
            secondary_cursor += secondary_take
            if not chart_primary and chart_secondary:
                chart_primary = chart_secondary
                primary_axis_unit = secondary_unit or "Value"
                chart_secondary = ()
                secondary_axis_unit = None
            else:
                primary_axis_unit = primary_unit
                secondary_axis_unit = (
                    secondary_unit if chart_secondary else None
                )
            title = primary_axis_unit
            if secondary_axis_unit:
                title += f" vs {secondary_axis_unit}"
            remaining = (
                primary_cursor < len(primary_tags)
                or secondary_cursor < len(secondary_tags)
            )
            if chunk_index or remaining:
                title += f" {chunk_index + 1}"
            title = chart_title(title)
            output.append(
                ExcelChartGroup(
                    title=title,
                    primary_unit=primary_axis_unit,
                    primary_tags=chart_primary,
                    secondary_unit=secondary_axis_unit,
                    secondary_tags=chart_secondary,
                )
            )
            chunk_index += 1
    return with_event_overlays(output)


class PlotDialog(tk.Toplevel):
    def __init__(
        self,
        parent: tk.Misc,
        *,
        rows: Sequence[Sequence[object]],
        tags: Sequence[TagIdentity],
        selected_tags: Sequence[TagIdentity],
        chart_mode: str,
        on_selection_changed: Callable[[tuple[TagIdentity, ...]], None],
        on_mode_changed: Callable[[str], None],
        python_options: PythonPlotOptions | None = None,
        excel_selected_tags: Sequence[TagIdentity] = (),
        excel_options: ExcelPlotOptions | None = None,
        on_python_options_changed: Callable[[PythonPlotOptions], None] | None = None,
        on_excel_selection_changed: Callable[[tuple[TagIdentity, ...]], None] | None = None,
        on_excel_options_changed: Callable[[ExcelPlotOptions], None] | None = None,
        on_excel_export: Callable[[], None] | None = None,
        series_styles: Mapping[tuple[str, str, str], str] | None = None,
        on_series_styles_changed: Callable[
            [dict[tuple[str, str, str], str]], None
        ] | None = None,
        range_start: datetime | None = None,
        range_end: datetime | None = None,
        condition_ranges: Sequence[tuple[datetime, datetime]] = (),
    ) -> None:
        super().__init__(parent)
        self.title("LENZ — Customize charts")
        self.geometry("1240x800")
        self.minsize(820, 600)
        self.transient(parent)
        configure_lenz_theme(self)
        self.rows = tuple(rows)
        self.range_start = range_start
        self.range_end = range_end
        self.condition_ranges = tuple(condition_ranges)
        self.tags = tuple(tags)
        self.excel_tags = tuple(tag for tag in self.tags if tag.numeric)
        self.on_selection_changed = on_selection_changed
        self.on_mode_changed = on_mode_changed
        self.on_python_options_changed = on_python_options_changed or (lambda _value: None)
        self.on_excel_selection_changed = on_excel_selection_changed or (lambda _value: None)
        self.on_excel_options_changed = on_excel_options_changed or (lambda _value: None)
        self.on_excel_export = on_excel_export
        self.on_series_styles_changed = on_series_styles_changed or (lambda _value: None)
        chart_mode = normalized_chart_mode(chart_mode)
        base_python = python_options or PythonPlotOptions(chart_mode=chart_mode)
        self.python_options = replace(base_python, chart_mode=chart_mode)
        self.excel_options = excel_options or ExcelPlotOptions()
        selected_keys = {tag.key for tag in selected_tags}
        excel_keys = {
            tag.key
            for tag in (excel_selected_tags or selected_tags)
        }
        self.tag_vars = {
            tag.key: tk.BooleanVar(value=tag.key in selected_keys)
            for tag in self.tags
        }
        self.excel_tag_vars = {
            tag.key: tk.BooleanVar(value=tag.key in excel_keys)
            for tag in self.excel_tags
        }
        style_values = series_styles or {}
        self.series_style_vars = {
            tag.key: tk.StringVar(
                value=PLOT_STYLE_LABELS[
                    (
                        normalize_plot_style(
                            style_values.get(tag.key, PLOT_STYLE_LINE)
                        )
                        if tag.numeric
                        else PLOT_STYLE_VERTICAL
                    )
                ]
            )
            for tag in self.tags
        }
        self._update_after_id: str | None = None
        self._excel_update_after_id: str | None = None
        self._excel_preview_page = 0
        self._excel_preview_signature = None
        self._excel_export_busy = False

        try:
            from matplotlib.backends.backend_tkagg import (
                FigureCanvasTkAgg,
                NavigationToolbar2Tk,
            )
            from matplotlib.figure import Figure
        except ImportError as exc:
            self.destroy()
            raise RuntimeError(
                "Plotting support is not installed. Run setup_lenz.bat again "
                "to install the current LENZ requirements."
            ) from exc

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        body.rowconfigure(1, weight=1)
        body.columnconfigure(0, weight=1)
        header, _action = build_workspace_header(
            body,
            title="Customize Charts",
            subtitle=(
                "Python and Excel charts have independent selections and formatting. "
                "Changes on one tab never overwrite the other."
            ),
            title_style="PL.DialogTitle.TLabel",
            padding=(0, 0, 0, 10),
        )
        header.grid(row=0, column=0, sticky="ew")
        self.notebook = ttk.Notebook(body)
        self.notebook.grid(row=1, column=0, sticky="nsew")
        python_tab = ttk.Frame(self.notebook, padding=8)
        excel_tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(python_tab, text="Python / Matplotlib")
        self.excel_tab_text = (
            "Excel preview and export"
            if self.on_excel_export is not None
            else "Excel preview"
        )
        self.notebook.add(excel_tab, text=self.excel_tab_text)

        self.figure = Figure(figsize=(8.5, 5.4), dpi=100)
        self.excel_figure = Figure(figsize=(8.5, 5.4), dpi=100)
        self._build_python_tab(
            python_tab,
            FigureCanvasTkAgg,
            NavigationToolbar2Tk,
        )
        self._build_excel_tab(
            excel_tab,
            FigureCanvasTkAgg,
            NavigationToolbar2Tk,
        )

        footer = ttk.Frame(body)
        footer.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        self.status_var = tk.StringVar()
        self.footer_status_var = tk.StringVar()
        ttk.Label(footer, textvariable=self.footer_status_var).pack(side="left")
        ttk.Button(footer, text="Close", command=self.destroy).pack(side="right")
        self.footer_action_button = ttk.Button(
            footer,
            text="Save Python chart…",
            command=self._save_python_chart,
            style="PL.Primary.TButton",
        )
        self.footer_action_button.pack(side="right", padx=(0, 6))
        self.bind("<Escape>", lambda _event: self.destroy())
        self.notebook.bind("<<NotebookTabChanged>>", self._sync_footer_status)
        self._update_plot()
        self._update_excel_preview()

    def _build_python_tab(
        self,
        tab: ttk.Frame,
        canvas_type,
        toolbar_type,
    ) -> None:
        tab.columnconfigure(1, weight=1)
        tab.rowconfigure(0, weight=1)
        self.python_selector_page = ScrollablePage(
            tab,
            minimum_content_width=350,
        )
        self.python_selector_page.canvas.configure(width=360)
        self.python_selector_page.grid(
            row=0,
            column=0,
            sticky="nsew",
            padx=(0, 10),
        )
        selector = self.python_selector_page.content
        selector.columnconfigure(0, weight=1)
        selector.rowconfigure(4, weight=1)
        controls = ttk.Frame(selector)
        controls.grid(row=0, column=0, sticky="ew", pady=(0, 5))
        ttk.Button(
            controls,
            text="Select all",
            command=lambda: self._set_all(self.tag_vars, True, False),
        ).pack(side="left")
        ttk.Button(
            controls,
            text="Clear all",
            command=lambda: self._set_all(self.tag_vars, False, False),
        ).pack(side="left", padx=(5, 0))

        self.chart_mode_var = tk.StringVar(value=self.python_options.chart_mode)
        layout = ttk.LabelFrame(selector, text="Layout", padding=5)
        layout.grid(row=1, column=0, sticky="ew", pady=(0, 5))
        ttk.Radiobutton(
            layout,
            text="Separate charts by unit",
            variable=self.chart_mode_var,
            value=CHART_MODE_SEPARATE,
            command=self._schedule_update,
        ).pack(anchor="w")
        ttk.Radiobutton(
            layout,
            text="Paired unit panels (two axes maximum)",
            variable=self.chart_mode_var,
            value=CHART_MODE_PAIRED,
            command=self._schedule_update,
        ).pack(anchor="w")
        ttk.Radiobutton(
            layout,
            text="Indexed overlay (first visible value = 100)",
            variable=self.chart_mode_var,
            value=CHART_MODE_INDEXED,
            command=self._schedule_update,
        ).pack(anchor="w")
        ttk.Label(
            layout,
            text="Indexed mode compares trends; unit panels preserve raw values.",
            wraplength=330,
        ).pack(anchor="w", pady=(3, 0))

        appearance = ttk.LabelFrame(selector, text="Appearance", padding=5)
        appearance.grid(row=2, column=0, sticky="ew", pady=(0, 5))
        appearance.columnconfigure(1, weight=1)
        self.python_title_var = tk.StringVar(value=self.python_options.title)
        self.python_x_label_var = tk.StringVar(value=self.python_options.x_label)
        self.python_line_width_var = tk.DoubleVar(value=self.python_options.line_width)
        self.python_marker_var = tk.StringVar(value=self.python_options.marker)
        self.python_show_legend_var = tk.BooleanVar(
            value=self.python_options.legend != "None"
        )
        self.python_legend_var = tk.StringVar(
            value=(
                self.python_options.legend
                if self.python_options.legend != "None"
                else "Best"
            )
        )
        self.python_grid_var = tk.BooleanVar(value=self.python_options.show_grid)
        self.python_palette_var = tk.StringVar(value=self.python_options.palette)
        self.python_line_styles_var = tk.BooleanVar(
            value=self.python_options.vary_line_styles
        )
        self.python_connect_discontinuities_var = tk.BooleanVar(
            value=self.python_options.connect_discontinuities
        )
        self.python_show_rolling_average_var = tk.BooleanVar(
            value=self.python_options.show_rolling_average
        )
        self.python_rolling_average_samples_var = tk.IntVar(
            value=self.python_options.rolling_average_samples
        )
        self.python_dpi_var = tk.IntVar(value=self.python_options.export_dpi)
        self.python_transparent_var = tk.BooleanVar(
            value=self.python_options.transparent_background
        )
        self._labeled_entry(appearance, 0, "Title", self.python_title_var, self._schedule_update)
        self._labeled_entry(appearance, 1, "X-axis label", self.python_x_label_var, self._schedule_update)
        ttk.Label(appearance, text="Line width").grid(row=2, column=0, sticky="w")
        line_width = ttk.Spinbox(
            appearance,
            from_=0.5,
            to=6.0,
            increment=0.25,
            textvariable=self.python_line_width_var,
            width=8,
            command=self._schedule_update,
        )
        line_width.grid(row=2, column=1, sticky="ew", pady=1)
        line_width.bind("<KeyRelease>", lambda _event: self._schedule_update())
        self._labeled_combo(
            appearance, 3, "Marker", self.python_marker_var, tuple(_MARKERS), self._schedule_update
        )
        self._labeled_combo(
            appearance,
            4,
            "Legend position",
            self.python_legend_var,
            tuple(name for name in _LEGEND_LOCATIONS if name != "None"),
            self._schedule_update,
        )
        ttk.Checkbutton(
            appearance,
            text="Show legends",
            variable=self.python_show_legend_var,
            command=self._schedule_update,
        ).grid(row=5, column=0, columnspan=2, sticky="w")
        self._labeled_combo(
            appearance,
            6,
            "Palette",
            self.python_palette_var,
            tuple(_PALETTES),
            self._schedule_update,
        )
        ttk.Checkbutton(
            appearance,
            text="Vary line patterns",
            variable=self.python_line_styles_var,
            command=self._schedule_update,
        ).grid(row=7, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(
            appearance,
            text="Show grid",
            variable=self.python_grid_var,
            command=self._schedule_update,
        ).grid(row=8, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(
            appearance,
            text=(
                "Connect lines across condition-excluded periods\n"
                "(off shows each matching run separately)"
            ),
            variable=self.python_connect_discontinuities_var,
            command=self._schedule_update,
        ).grid(row=9, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(
            appearance,
            text="Show rolling average",
            variable=self.python_show_rolling_average_var,
            command=self._schedule_update,
        ).grid(row=10, column=0, columnspan=2, sticky="w")
        self._labeled_python_spinbox(
            appearance,
            11,
            "Rolling window (samples)",
            self.python_rolling_average_samples_var,
            2,
            500,
            1,
        )
        self._labeled_python_spinbox(
            appearance,
            12,
            "Image DPI",
            self.python_dpi_var,
            72,
            600,
            10,
        )
        ttk.Checkbutton(
            appearance,
            text="Transparent image background",
            variable=self.python_transparent_var,
            command=self._schedule_update,
        ).grid(row=13, column=0, columnspan=2, sticky="w")

        range_frame = ttk.LabelFrame(selector, text="Visible X-axis range", padding=5)
        range_frame.grid(row=3, column=0, sticky="ew", pady=(0, 5))
        range_frame.columnconfigure(1, weight=1)
        self.python_x_start_var = tk.DoubleVar(value=self.python_options.x_start * 100)
        self.python_x_end_var = tk.DoubleVar(value=self.python_options.x_end * 100)
        self._range_scale(
            range_frame,
            0,
            "Start",
            self.python_x_start_var,
            self._schedule_update,
        )
        self._range_scale(
            range_frame,
            1,
            "End",
            self.python_x_end_var,
            self._schedule_update,
        )
        self.python_range_text_var = tk.StringVar()
        ttk.Label(
            range_frame,
            textvariable=self.python_range_text_var,
            wraplength=330,
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(2, 0))

        self.selector_canvas = self._variable_selector(
            selector,
            row=4,
            variables=self.tag_vars,
            callback=self._schedule_update,
            tags=self.tags,
        )
        plot_frame = ttk.Frame(tab)
        plot_frame.grid(row=0, column=1, sticky="nsew")
        plot_frame.columnconfigure(0, weight=1)
        plot_frame.rowconfigure(0, weight=1)
        self.canvas = canvas_type(self.figure, master=plot_frame)
        self.canvas.get_tk_widget().grid(row=0, column=0, sticky="nsew")
        self.python_toolbar = toolbar_type(
            self.canvas,
            plot_frame,
            pack_toolbar=False,
        )
        self.python_toolbar.update()
        self.python_toolbar.grid(row=1, column=0, sticky="ew")
        ttk.Label(
            plot_frame,
            text=HOVER_HELP,
            foreground="#52616D",
        ).grid(row=2, column=0, sticky="w", pady=(2, 0))
        self.python_value_inspector = MatplotlibValueInspector(
            self.canvas,
            self.figure,
        )

    def _build_excel_tab(
        self,
        tab: ttk.Frame,
        canvas_type,
        toolbar_type,
    ) -> None:
        tab.columnconfigure(1, weight=1)
        tab.rowconfigure(0, weight=1)
        self.excel_selector_page = ScrollablePage(
            tab,
            minimum_content_width=350,
        )
        self.excel_selector_page.canvas.configure(width=360)
        self.excel_selector_page.grid(
            row=0,
            column=0,
            sticky="nsew",
            padx=(0, 10),
        )
        selector = self.excel_selector_page.content
        selector.columnconfigure(0, weight=1)
        selector.rowconfigure(5, weight=1)
        controls = ttk.Frame(selector)
        controls.grid(row=0, column=0, sticky="ew", pady=(0, 5))
        ttk.Button(
            controls,
            text="Select all",
            command=lambda: self._set_all(self.excel_tag_vars, True, True),
        ).pack(side="left")
        ttk.Button(
            controls,
            text="Clear all",
            command=lambda: self._set_all(self.excel_tag_vars, False, True),
        ).pack(side="left", padx=(5, 0))

        self.excel_layout_var = tk.StringVar(value=self.excel_options.layout)
        layout = ttk.LabelFrame(selector, text="Excel axis layout", padding=5)
        layout.grid(row=1, column=0, sticky="ew", pady=(0, 5))
        ttk.Radiobutton(
            layout,
            text="Pair two units per chart",
            variable=self.excel_layout_var,
            value=EXCEL_LAYOUT_PAIRED,
            command=self._schedule_excel_update,
        ).pack(anchor="w")
        ttk.Radiobutton(
            layout,
            text="One unit per chart",
            variable=self.excel_layout_var,
            value=EXCEL_LAYOUT_SEPARATE,
            command=self._schedule_excel_update,
        ).pack(anchor="w")
        ttk.Radiobutton(
            layout,
            text="Indexed overlay (all variables)",
            variable=self.excel_layout_var,
            value=EXCEL_LAYOUT_INDEXED,
            command=self._schedule_excel_update,
        ).pack(anchor="w")
        ttk.Label(
            layout,
            text=(
                "Raw-value charts use at most primary and secondary axes. "
                "Indexed mode puts unlike variables on one comparable scale. "
                "Text events stay in workbook data and are labeled on the Python chart."
            ),
            wraplength=330,
        ).pack(anchor="w", pady=(3, 0))

        unit_values = ("Auto", *group_tags_by_unit(self.excel_tags).keys())
        axes = ttk.LabelFrame(selector, text="First chart unit priority", padding=5)
        axes.grid(row=2, column=0, sticky="ew", pady=(0, 5))
        axes.columnconfigure(1, weight=1)
        self.excel_primary_unit_var = tk.StringVar(value=self.excel_options.primary_unit)
        self.excel_secondary_unit_var = tk.StringVar(value=self.excel_options.secondary_unit)
        self.excel_primary_unit_combo = self._labeled_combo(
            axes, 0, "Primary", self.excel_primary_unit_var, unit_values, self._schedule_excel_update
        )
        self.excel_secondary_unit_combo = self._labeled_combo(
            axes, 1, "Secondary", self.excel_secondary_unit_var, unit_values, self._schedule_excel_update
        )

        appearance = ttk.LabelFrame(selector, text="Excel appearance", padding=5)
        appearance.grid(row=3, column=0, sticky="ew", pady=(0, 5))
        appearance.columnconfigure(1, weight=1)
        self.excel_title_var = tk.StringVar(value=self.excel_options.title_prefix)
        self.excel_x_label_var = tk.StringVar(value=self.excel_options.x_label)
        self.excel_line_width_var = tk.DoubleVar(value=self.excel_options.line_width)
        self.excel_show_legend_var = tk.BooleanVar(
            value=self.excel_options.legend != "None"
        )
        self.excel_legend_var = tk.StringVar(
            value=(
                self.excel_options.legend
                if self.excel_options.legend != "None"
                else "Bottom"
            )
        )
        self.excel_grid_var = tk.BooleanVar(value=self.excel_options.show_grid)
        self.excel_width_var = tk.DoubleVar(value=self.excel_options.chart_width)
        self.excel_height_var = tk.DoubleVar(value=self.excel_options.chart_height)
        self.excel_marker_var = tk.StringVar(value=self.excel_options.marker)
        self.excel_palette_var = tk.StringVar(value=self.excel_options.palette)
        self.excel_line_styles_var = tk.BooleanVar(
            value=self.excel_options.vary_line_styles
        )
        self.excel_point_budget_var = tk.IntVar(
            value=self.excel_options.point_budget
        )
        self.excel_include_raw_data_var = tk.BooleanVar(
            value=self.excel_options.include_raw_data
        )
        self._labeled_entry(appearance, 0, "Title prefix", self.excel_title_var, self._schedule_excel_update)
        self._labeled_entry(appearance, 1, "X-axis label", self.excel_x_label_var, self._schedule_excel_update)
        self._labeled_combo(
            appearance,
            2,
            "Legend position",
            self.excel_legend_var,
            tuple(name for name in _EXCEL_LEGENDS if name != "None"),
            self._schedule_excel_update,
        )
        ttk.Checkbutton(
            appearance,
            text="Show legends",
            variable=self.excel_show_legend_var,
            command=self._schedule_excel_update,
        ).grid(row=3, column=0, columnspan=2, sticky="w")
        self._labeled_combo(
            appearance,
            4,
            "Marker",
            self.excel_marker_var,
            tuple(_MARKERS),
            self._schedule_excel_update,
        )
        self._labeled_combo(
            appearance,
            5,
            "Palette",
            self.excel_palette_var,
            tuple(_PALETTES),
            self._schedule_excel_update,
        )
        self._labeled_spinbox(
            appearance, 6, "Line width", self.excel_line_width_var, 0.5, 6.0, 0.25
        )
        self._labeled_spinbox(
            appearance, 7, "Width (cm)", self.excel_width_var, 12.0, 40.0, 1.0
        )
        self._labeled_spinbox(
            appearance, 8, "Height (cm)", self.excel_height_var, 8.0, 28.0, 1.0
        )
        self._labeled_spinbox(
            appearance,
            9,
            "Chart points",
            self.excel_point_budget_var,
            EXCEL_CHART_MIN_POINTS,
            EXCEL_CHART_MAX_POINTS,
            500,
        )
        ttk.Checkbutton(
            appearance,
            text="Vary line patterns",
            variable=self.excel_line_styles_var,
            command=self._schedule_excel_update,
        ).grid(row=10, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(
            appearance,
            text="Show primary grid",
            variable=self.excel_grid_var,
            command=self._schedule_excel_update,
        ).grid(row=11, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(
            appearance,
            text="Include detailed Raw Data audit sheet",
            variable=self.excel_include_raw_data_var,
            command=self._schedule_excel_update,
        ).grid(row=12, column=0, columnspan=2, sticky="w")
        ttk.Label(
            appearance,
            text="Point limit uses a full-range, extrema-preserving sample.",
            wraplength=330,
        ).grid(row=13, column=0, columnspan=2, sticky="w", pady=(2, 0))

        range_frame = ttk.LabelFrame(selector, text="Excel X-axis range", padding=5)
        range_frame.grid(row=4, column=0, sticky="ew", pady=(0, 5))
        range_frame.columnconfigure(1, weight=1)
        self.excel_x_start_var = tk.DoubleVar(value=self.excel_options.x_start * 100)
        self.excel_x_end_var = tk.DoubleVar(value=self.excel_options.x_end * 100)
        self._range_scale(
            range_frame,
            0,
            "Start",
            self.excel_x_start_var,
            self._schedule_excel_update,
        )
        self._range_scale(
            range_frame,
            1,
            "End",
            self.excel_x_end_var,
            self._schedule_excel_update,
        )
        self.excel_range_text_var = tk.StringVar()
        ttk.Label(
            range_frame,
            textvariable=self.excel_range_text_var,
            wraplength=330,
        ).grid(row=2, column=0, columnspan=3, sticky="w", pady=(2, 0))

        self.excel_selector_canvas = self._variable_selector(
            selector,
            row=5,
            variables=self.excel_tag_vars,
            callback=self._schedule_excel_update,
            tags=self.excel_tags,
        )
        preview = ttk.Frame(tab)
        preview.grid(row=0, column=1, sticky="nsew")
        preview.columnconfigure(0, weight=1)
        preview.rowconfigure(1, weight=1)
        self.excel_status_var = tk.StringVar()
        preview_header = ttk.Frame(preview)
        preview_header.grid(row=0, column=0, sticky="ew", pady=(0, 5))
        preview_header.columnconfigure(0, weight=1)
        ttk.Label(
            preview_header,
            textvariable=self.excel_status_var,
        ).grid(row=0, column=0, sticky="w")
        self.excel_page_var = tk.StringVar()
        self.excel_previous_button = ttk.Button(
            preview_header,
            text="‹ Previous",
            command=lambda: self._change_excel_preview_page(-1),
        )
        self.excel_previous_button.grid(row=0, column=1, padx=(8, 4))
        self.excel_page_label = ttk.Label(
            preview_header,
            textvariable=self.excel_page_var,
        )
        self.excel_page_label.grid(row=0, column=2, padx=4)
        self.excel_next_button = ttk.Button(
            preview_header,
            text="Next ›",
            command=lambda: self._change_excel_preview_page(1),
        )
        self.excel_next_button.grid(row=0, column=3, padx=(4, 0))
        self.excel_canvas = canvas_type(self.excel_figure, master=preview)
        self.excel_canvas.get_tk_widget().grid(row=1, column=0, sticky="nsew")
        self.excel_toolbar = toolbar_type(
            self.excel_canvas,
            preview,
            pack_toolbar=False,
        )
        self.excel_toolbar.update()
        self.excel_toolbar.grid(row=2, column=0, sticky="ew")
        ttk.Label(
            preview,
            text=HOVER_HELP,
            foreground="#52616D",
        ).grid(row=3, column=0, sticky="w", pady=(2, 0))
        self.excel_value_inspector = MatplotlibValueInspector(
            self.excel_canvas,
            self.excel_figure,
        )

    def _labeled_entry(self, parent, row, label, variable, callback) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
        entry = ttk.Entry(parent, textvariable=variable, width=22)
        entry.grid(row=row, column=1, sticky="ew", pady=1)
        entry.bind("<KeyRelease>", lambda _event: callback())

    def _labeled_combo(self, parent, row, label, variable, values, callback):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
        combo = ttk.Combobox(
            parent,
            textvariable=variable,
            values=values,
            state="readonly",
            width=18,
        )
        combo.grid(row=row, column=1, sticky="ew", pady=1)
        combo.bind("<<ComboboxSelected>>", lambda _event: callback())
        return combo

    def _sync_footer_status(self, _event=None) -> None:
        """Show status for the chart tab the engineer is currently viewing."""
        try:
            active_tab = self.notebook.tab(self.notebook.select(), "text")
        except (AttributeError, tk.TclError):
            return
        if active_tab == self.excel_tab_text:
            message = self.excel_status_var.get()
            if self.on_excel_export is None:
                self.footer_action_button.pack_forget()
            else:
                self.footer_action_button.configure(
                    text="Export Excel workbook…",
                    command=self._request_excel_export,
                    state="disabled" if self._excel_export_busy else "normal",
                )
                if not self.footer_action_button.winfo_manager():
                    self.footer_action_button.pack(side="right", padx=(0, 6))
        else:
            message = self.status_var.get()
            self.footer_action_button.configure(
                text="Save Python chart…",
                command=self._save_python_chart,
                state="normal",
            )
            if not self.footer_action_button.winfo_manager():
                self.footer_action_button.pack(side="right", padx=(0, 6))
        self.footer_status_var.set(message)

    def _request_excel_export(self) -> None:
        """Commit Excel controls before delegating workbook creation."""
        if self.on_excel_export is None or self._excel_export_busy:
            return
        self.apply_pending_updates()
        self.on_excel_export()

    def set_excel_export_busy(self, busy: bool) -> None:
        """Keep the child export action in sync with the parent worker state."""
        self._excel_export_busy = bool(busy)
        self._sync_footer_status()

    def _sync_excel_layout_controls(self, layout: str) -> None:
        """Disable raw-axis priorities when the indexed layout makes them irrelevant."""
        state = "disabled" if layout == EXCEL_LAYOUT_INDEXED else "readonly"
        self.excel_primary_unit_combo.configure(state=state)
        self.excel_secondary_unit_combo.configure(state=state)

    def _labeled_spinbox(self, parent, row, label, variable, start, end, increment) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
        spinbox = ttk.Spinbox(
            parent,
            from_=start,
            to=end,
            increment=increment,
            textvariable=variable,
            width=8,
            command=self._schedule_excel_update,
        )
        spinbox.grid(row=row, column=1, sticky="ew", pady=1)
        spinbox.bind("<KeyRelease>", lambda _event: self._schedule_excel_update())

    def _labeled_python_spinbox(
        self,
        parent,
        row,
        label,
        variable,
        start,
        end,
        increment,
    ) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
        spinbox = ttk.Spinbox(
            parent,
            from_=start,
            to=end,
            increment=increment,
            textvariable=variable,
            width=8,
            command=self._schedule_update,
        )
        spinbox.grid(row=row, column=1, sticky="ew", pady=1)
        spinbox.bind("<KeyRelease>", lambda _event: self._schedule_update())

    def _range_scale(self, parent, row, label, variable, callback) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
        value_text = tk.StringVar(value=f"{variable.get():.0f}%")

        def changed(raw_value: str) -> None:
            value_text.set(f"{float(raw_value):.0f}%")
            callback()

        scale = ttk.Scale(
            parent,
            from_=0,
            to=100,
            variable=variable,
            command=changed,
        )
        scale.grid(row=row, column=1, sticky="ew", padx=(5, 0))
        ttk.Label(parent, textvariable=value_text, width=5, anchor="e").grid(
            row=row,
            column=2,
            sticky="e",
            padx=(4, 0),
        )

    def _variable_selector(self, parent, *, row, variables, callback, tags):
        shell = ttk.LabelFrame(parent, text="Variables", padding=4)
        shell.grid(row=row, column=0, sticky="nsew")
        shell.columnconfigure(0, weight=1)
        shell.rowconfigure(0, weight=1)
        canvas = tk.Canvas(shell, width=340, height=150, highlightthickness=0)
        vertical = ttk.Scrollbar(shell, orient="vertical", command=canvas.yview)
        horizontal = ttk.Scrollbar(
            shell,
            orient="horizontal",
            command=canvas.xview,
        )
        canvas.configure(
            yscrollcommand=vertical.set,
            xscrollcommand=horizontal.set,
        )
        canvas.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        frame = ttk.Frame(canvas)
        window_id = canvas.create_window((0, 0), window=frame, anchor="nw")
        def sync_variable_region(_event=None) -> None:
            canvas.itemconfigure(
                window_id,
                width=max(canvas.winfo_width(), frame.winfo_reqwidth()),
            )
            canvas.configure(scrollregion=canvas.bbox("all"))

        frame.bind("<Configure>", sync_variable_region)
        canvas.bind("<Configure>", sync_variable_region)
        for row_index, tag in enumerate(tags):
            ttk.Checkbutton(
                frame,
                text=tag.display,
                variable=variables[tag.key],
                command=callback,
            ).grid(row=row_index, column=0, sticky="w", pady=1)
            style = ttk.Combobox(
                frame,
                textvariable=self.series_style_vars[tag.key],
                values=tuple(PLOT_STYLE_LABELS.values()),
                state="readonly" if tag.numeric else "disabled",
                width=22,
            )
            style.grid(row=row_index, column=1, sticky="e", padx=(8, 0), pady=1)
            style.bind(
                "<<ComboboxSelected>>",
                lambda _event: self._series_style_changed(),
            )
        return canvas

    def _series_style_changed(self) -> None:
        reverse = {label: key for key, label in PLOT_STYLE_LABELS.items()}
        styles = {
            key: reverse.get(variable.get(), PLOT_STYLE_LINE)
            for key, variable in self.series_style_vars.items()
        }
        self.on_series_styles_changed(styles)
        self._schedule_update()
        self._schedule_excel_update()

    def _series_style(self, tag: TagIdentity) -> str:
        if not tag.numeric:
            return PLOT_STYLE_VERTICAL
        reverse = {label: key for key, label in PLOT_STYLE_LABELS.items()}
        return reverse.get(self.series_style_vars[tag.key].get(), PLOT_STYLE_LINE)

    def _series_styles(self) -> dict[tuple[str, str, str], str]:
        return {tag.key: self._series_style(tag) for tag in self.tags}

    def _draw_series(
        self,
        axis,
        tag: TagIdentity,
        times,
        values,
        *,
        color: str,
        linewidth: float,
        marker,
        linestyle: str,
        connect_discontinuities: bool = True,
        show_rolling_average: bool = False,
        rolling_average_samples: int = 15,
    ):
        style = self._series_style(tag)
        if style == PLOT_STYLE_VERTICAL:
            first = None
            visible_index = 0
            for timestamp, value in zip(times, values):
                if not math.isfinite(value):
                    continue
                line = axis.axvline(
                    timestamp,
                    color=color,
                    linewidth=linewidth,
                    linestyle=linestyle,
                    alpha=0.8,
                    label=tag.tag if visible_index == 0 else "_nolegend_",
                )
                line.set_gid(tag.display)
                if first is None:
                    first = line
                visible_index += 1
            return first
        if style == PLOT_STYLE_POINTS:
            plotted = tuple(
                (timestamp, value)
                for timestamp, value in zip(times, values)
                if math.isfinite(value)
            )
            line = axis.plot(
                [point[0] for point in plotted],
                [point[1] for point in plotted],
                linewidth=0,
                marker=marker or "o",
                markersize=4,
                color=color,
                linestyle="None",
                label=tag.tag,
            )[0]
            line.set_gid(tag.display)
            return line
        if connect_discontinuities:
            plotted = tuple(
                (timestamp, value)
                for timestamp, value in zip(times, values)
                if math.isfinite(value)
            )
            plot_times = [point[0] for point in plotted]
            plot_values = [point[1] for point in plotted]
        else:
            # Condition matching inserts non-finite values at run boundaries.
            # Matplotlib keeps those breaks inside one fast Line2D artist.
            plot_times = list(times)
            plot_values = list(values)
        line = axis.plot(
            plot_times,
            plot_values,
            linewidth=(
                min(0.9, linewidth)
                if show_rolling_average
                else linewidth
            ),
            marker=marker,
            markersize=4,
            color=color,
            linestyle=linestyle,
            alpha=0.3 if show_rolling_average else 1.0,
            drawstyle=(
                "steps-post"
                if tag.source_kind == "historian"
                and historian_map_is_discrete(tag.map_name)
                else "default"
            ),
            label=f"{tag.tag} raw" if show_rolling_average else tag.tag,
        )[0]
        line.set_gid(tag.display)
        if show_rolling_average:
            averaged_values = rolling_average_values(
                plot_values,
                rolling_average_samples,
            )
            trend_line = axis.plot(
                plot_times,
                averaged_values,
                linewidth=max(1.5, linewidth),
                marker=None,
                color=color,
                linestyle=linestyle,
                label=(
                    f"{tag.tag} ({rolling_average_samples}-sample "
                    "rolling average)"
                ),
            )[0]
            trend_line.set_gid(
                f"{tag.display} | {rolling_average_samples}-sample "
                "trailing average"
            )
            return trend_line
        return line

    def _set_all(self, variables, value: bool, excel: bool) -> None:
        for variable in variables.values():
            variable.set(value)
        if excel:
            self._schedule_excel_update()
        else:
            self._schedule_update()

    def _schedule_update(self) -> None:
        if self._update_after_id is not None:
            self.after_cancel(self._update_after_id)
        self._update_after_id = self.after(80, self._update_plot)

    def _schedule_excel_update(self) -> None:
        if self._excel_update_after_id is not None:
            self.after_cancel(self._excel_update_after_id)
        self._excel_update_after_id = self.after(80, self._update_excel_preview)

    def _change_excel_preview_page(self, delta: int) -> None:
        self._excel_preview_page = max(
            0,
            self._excel_preview_page + delta,
        )
        self._update_excel_preview()

    def _selected(self) -> tuple[TagIdentity, ...]:
        return tuple(tag for tag in self.tags if self.tag_vars[tag.key].get())

    def _excel_selected(self) -> tuple[TagIdentity, ...]:
        return tuple(
            tag
            for tag in self.excel_tags
            if self.excel_tag_vars[tag.key].get()
        )

    @staticmethod
    def _float_value(variable: tk.Variable, default: float) -> float:
        try:
            value = float(variable.get())
        except (ValueError, tk.TclError):
            return default
        return value if math.isfinite(value) else default

    def _current_python_options(self) -> PythonPlotOptions:
        start, end = normalized_fraction_range(
            self.python_x_start_var.get() / 100,
            self.python_x_end_var.get() / 100,
        )
        self.python_x_start_var.set(start * 100)
        self.python_x_end_var.set(end * 100)
        mode = normalized_chart_mode(self.chart_mode_var.get())
        marker = self.python_marker_var.get()
        legend = self.python_legend_var.get()
        if not self.python_show_legend_var.get():
            legend = "None"
        return PythonPlotOptions(
            chart_mode=mode,
            x_start=start,
            x_end=end,
            title=self.python_title_var.get().strip() or "Matching data over time",
            x_label=self.python_x_label_var.get().strip() or "Time",
            line_width=min(6.0, max(0.5, self._float_value(self.python_line_width_var, 1.5))),
            marker=marker if marker in _MARKERS else "None",
            legend=legend if legend in _LEGEND_LOCATIONS else "Best",
            show_grid=self.python_grid_var.get(),
            palette=(
                self.python_palette_var.get()
                if self.python_palette_var.get() in _PALETTES
                else "Engineering"
            ),
            vary_line_styles=self.python_line_styles_var.get(),
            export_dpi=min(
                600,
                max(
                    72,
                    int(
                        self._float_value(
                            self.python_dpi_var,
                            180,
                        )
                    ),
                ),
            ),
            transparent_background=self.python_transparent_var.get(),
            connect_discontinuities=(
                self.python_connect_discontinuities_var.get()
            ),
            show_rolling_average=self.python_show_rolling_average_var.get(),
            rolling_average_samples=min(
                500,
                max(
                    2,
                    int(
                        self._float_value(
                            self.python_rolling_average_samples_var,
                            15,
                        )
                    ),
                ),
            ),
        )

    def _current_excel_options(self) -> ExcelPlotOptions:
        start, end = normalized_fraction_range(
            self.excel_x_start_var.get() / 100,
            self.excel_x_end_var.get() / 100,
        )
        self.excel_x_start_var.set(start * 100)
        self.excel_x_end_var.set(end * 100)
        layout = self.excel_layout_var.get()
        if layout not in EXCEL_LAYOUTS:
            layout = EXCEL_LAYOUT_PAIRED
        legend = self.excel_legend_var.get()
        if not self.excel_show_legend_var.get():
            legend = "None"
        return ExcelPlotOptions(
            layout=layout,
            x_start=start,
            x_end=end,
            title_prefix=self.excel_title_var.get().strip(),
            x_label=self.excel_x_label_var.get().strip() or "Time",
            line_width=min(6.0, max(0.5, self._float_value(self.excel_line_width_var, 1.75))),
            legend=legend if legend in _EXCEL_LEGENDS else "Bottom",
            show_grid=self.excel_grid_var.get(),
            chart_width=min(40.0, max(12.0, self._float_value(self.excel_width_var, 23.0))),
            chart_height=min(28.0, max(8.0, self._float_value(self.excel_height_var, 12.5))),
            primary_unit=self.excel_primary_unit_var.get() or "Auto",
            secondary_unit=self.excel_secondary_unit_var.get() or "Auto",
            marker=(
                self.excel_marker_var.get()
                if self.excel_marker_var.get() in _MARKERS
                else "None"
            ),
            palette=(
                self.excel_palette_var.get()
                if self.excel_palette_var.get() in _PALETTES
                else "Engineering"
            ),
            vary_line_styles=self.excel_line_styles_var.get(),
            point_budget=min(
                EXCEL_CHART_MAX_POINTS,
                max(
                    EXCEL_CHART_MIN_POINTS,
                    int(
                        self._float_value(
                            self.excel_point_budget_var,
                            EXCEL_CHART_DEFAULT_POINTS,
                        )
                    ),
                ),
            ),
            include_raw_data=self.excel_include_raw_data_var.get(),
        )

    @staticmethod
    def _apply_legend(
        axis,
        legend_name: str,
        *,
        handles=None,
        labels=None,
    ) -> None:
        location = _LEGEND_LOCATIONS.get(legend_name, "best")
        if location == "none":
            return
        if handles is None or labels is None:
            handles, labels = axis.get_legend_handles_labels()
        if not handles:
            return
        kwargs = {
            "handles": handles,
            "labels": labels,
            "loc": location,
            "fontsize": 8,
            "frameon": legend_name == "Best",
        }
        if legend_name == "Best":
            kwargs["framealpha"] = 0.9
            kwargs["facecolor"] = "white"
        if legend_name == "Bottom":
            # An upper-center anchor makes the legend extend away from the
            # date ticks instead of back up into them.
            kwargs["loc"] = "upper center"
            kwargs["bbox_to_anchor"] = (0.5, -0.28)
            kwargs["ncol"] = min(4, len(labels))
        elif legend_name == "Top":
            kwargs["loc"] = "lower center"
            kwargs["bbox_to_anchor"] = (0.5, 1.02)
            kwargs["ncol"] = min(4, len(labels))
        elif legend_name == "Right":
            kwargs["loc"] = "center left"
            kwargs["bbox_to_anchor"] = (1.02, 0.5)
        elif legend_name == "Left":
            kwargs["loc"] = "center right"
            kwargs["bbox_to_anchor"] = (-0.02, 0.5)
        axis.legend(**kwargs)

    @staticmethod
    def _apply_figure_legend(
        figure,
        handles,
        labels,
        legend_name: str,
    ) -> tuple[float, float, float, float]:
        """Place a multi-panel legend in a reserved figure gutter."""
        if not handles or legend_name == "None":
            return (0.02, 0.03, 0.98, 0.95)
        placement = "Top" if legend_name == "Best" else legend_name
        kwargs = {
            "handles": handles,
            "labels": labels,
            "fontsize": 8,
            "frameon": False,
        }
        if placement == "Bottom":
            kwargs.update(
                loc="lower center",
                bbox_to_anchor=(0.5, 0.015),
                ncol=min(4, len(labels)),
            )
            rect = (0.02, 0.13, 0.98, 0.95)
        elif placement == "Right":
            kwargs.update(
                loc="center right",
                bbox_to_anchor=(0.99, 0.5),
            )
            rect = (0.02, 0.03, 0.82, 0.95)
        elif placement == "Left":
            kwargs.update(
                loc="center left",
                bbox_to_anchor=(0.01, 0.5),
            )
            rect = (0.18, 0.03, 0.98, 0.95)
        else:
            kwargs.update(
                loc="upper center",
                bbox_to_anchor=(0.5, 0.94),
                ncol=min(4, len(labels)),
            )
            rect = (0.02, 0.03, 0.98, 0.90)
        figure.legend(**kwargs)
        return rect

    @staticmethod
    def _format_time_axis(axis) -> None:
        from matplotlib.dates import AutoDateLocator, ConciseDateFormatter

        locator = AutoDateLocator(minticks=4, maxticks=8)
        axis.xaxis.set_major_locator(locator)
        axis.xaxis.set_major_formatter(ConciseDateFormatter(locator))
        axis.tick_params(axis="both", labelsize=8)

    @staticmethod
    def _visible_series(
        times: Sequence[datetime],
        values: Sequence[float],
        bounds: tuple[datetime, datetime] | None,
    ) -> tuple[list[datetime], list[float]]:
        if bounds is None:
            return list(times), list(values)
        visible = [
            (timestamp, value)
            for timestamp, value in zip(times, values)
            if bounds[0] <= timestamp <= bounds[1]
        ]
        return (
            [timestamp for timestamp, _value in visible],
            [value for _timestamp, value in visible],
        )

    @staticmethod
    def _visible_events(
        times: Sequence[datetime],
        values: Sequence[str],
        bounds: tuple[datetime, datetime] | None,
    ) -> tuple[list[datetime], list[str]]:
        if bounds is None:
            return list(times), list(values)
        visible = [
            (timestamp, value)
            for timestamp, value in zip(times, values)
            if bounds[0] <= timestamp <= bounds[1]
        ]
        return (
            [timestamp for timestamp, _value in visible],
            [value for _timestamp, value in visible],
        )

    @staticmethod
    def _draw_text_events(
        axis,
        tag: TagIdentity,
        times: Sequence[datetime],
        values: Sequence[str],
        *,
        color: str,
        linewidth: float,
        linestyle: str,
        show_labels: bool,
    ):
        first = None
        label_step = max(1, math.ceil(len(times) / MAX_VISIBLE_EVENT_LABELS))
        for index, (timestamp, value) in enumerate(zip(times, values)):
            line = axis.axvline(
                timestamp,
                color=color,
                linewidth=linewidth,
                linestyle=linestyle,
                alpha=0.78,
                label=tag.tag if index == 0 else "_nolegend_",
            )
            line.set_gid(f"{tag.display}\nText: {value}")
            if first is None:
                first = line
            if show_labels and index % label_step == 0:
                annotation = axis.annotate(
                    f"{tag.tag}: {value}",
                    xy=(timestamp, 1.0),
                    xycoords=("data", "axes fraction"),
                    xytext=(3, -4 - (index % 3) * 11),
                    textcoords="offset points",
                    rotation=90,
                    ha="left",
                    va="top",
                    fontsize=7,
                    color=color,
                    clip_on=True,
                    annotation_clip=True,
                )
                annotation.set_in_layout(False)
        return first

    def _draw_event_tag(
        self,
        axis,
        tag: TagIdentity,
        series: Mapping[
            tuple[str, str, str],
            tuple[list[datetime], list[float]],
        ],
        events: Mapping[
            tuple[str, str, str],
            tuple[list[datetime], list[str]],
        ],
        bounds: tuple[datetime, datetime] | None,
        *,
        color: str,
        linewidth: float,
        marker,
        linestyle: str,
        show_labels: bool,
    ) -> tuple[object | None, int]:
        if tag.numeric:
            times, values = self._visible_series(
                *series.get(tag.key, ([], [])),
                bounds,
            )
            if not times:
                return None, 0
            return (
                self._draw_series(
                    axis,
                    tag,
                    times,
                    values,
                    color=color,
                    linewidth=linewidth,
                    marker=marker,
                    linestyle=linestyle,
                ),
                len(times),
            )
        times, values = self._visible_events(
            *events.get(tag.key, ([], [])),
            bounds,
        )
        if not times:
            return None, 0
        return (
            self._draw_text_events(
                axis,
                tag,
                times,
                values,
                color=color,
                linewidth=linewidth,
                linestyle=linestyle,
                show_labels=show_labels,
            ),
            len(times),
        )

    def _update_plot(self) -> None:
        """Render raw unit panels or an explicitly normalized trend overlay."""
        self._update_after_id = None
        requested = self._selected()
        selected, omitted = limit_plot_tags(requested)
        if omitted:
            selected_keys = {tag.key for tag in selected}
            for key, variable in self.tag_vars.items():
                if key not in selected_keys:
                    variable.set(False)
        options = self._current_python_options()
        self.python_options = options
        self.on_selection_changed(selected)
        self.on_mode_changed(options.chart_mode)
        self.on_python_options_changed(options)
        series = plot_series(
            self.rows,
            selected,
            condition_ranges=self.condition_ranges,
        )
        events = plot_events(self.rows, selected)
        self.figure.clear()
        event_tags = tuple(
            tag
            for tag in selected
            if not tag.numeric
            or self._series_style(tag) == PLOT_STYLE_VERTICAL
        )
        regular_tags = tuple(
            tag for tag in selected if tag.numeric and tag not in event_tags
        )
        groups = group_tags_by_unit(regular_tags)
        selected_style_indexes = {
            tag.key: index for index, tag in enumerate(selected)
        }
        point_count = 0
        time_sources = dict(series)
        time_sources.update(
            {
                key: (times, [0.0] * len(times))
                for key, (times, _values) in events.items()
            }
        )
        bounds = _time_bounds(
            time_sources,
            options.x_start,
            options.x_end,
            self.range_start,
            self.range_end,
        )
        marker = _MARKERS[options.marker]
        colors = palette_colors(options.palette)

        if options.chart_mode == CHART_MODE_INDEXED and groups:
            axis = self.figure.add_subplot(111)
            baseline_count = 0
            legend_lines = []
            legend_labels = []
            for series_index, tag in enumerate(regular_tags):
                times, values = self._visible_series(*series[tag.key], bounds)
                if not times:
                    continue
                indexed, baseline = indexed_values(values)
                if baseline is None:
                    continue
                line = self._draw_series(
                    axis, tag, times, indexed,
                    linewidth=options.line_width,
                    marker=marker,
                    color=colors[series_index % len(colors)],
                    linestyle=line_style(series_index, options.vary_line_styles),
                    connect_discontinuities=options.connect_discontinuities,
                    show_rolling_average=options.show_rolling_average,
                    rolling_average_samples=options.rolling_average_samples,
                )
                if line is None:
                    continue
                legend_lines.append(line)
                legend_labels.append(tag.tag)
                point_count += len(times)
                baseline_count += 1
            for tag in event_tags:
                style_index = selected_style_indexes[tag.key]
                line, event_count = self._draw_event_tag(
                    axis,
                    tag,
                    series,
                    events,
                    bounds,
                    linewidth=options.line_width,
                    marker=marker,
                    color=colors[style_index % len(colors)],
                    linestyle=line_style(
                        style_index,
                        options.vary_line_styles,
                    ),
                    show_labels=not tag.numeric,
                )
                if line is not None:
                    legend_lines.append(line)
                    legend_labels.append(tag.tag)
                    point_count += event_count
            axis.axhline(100, color="#6B7280", linewidth=0.8, alpha=0.55)
            axis.set_ylabel("Index (first visible value = 100)")
            axis.set_xlabel(options.x_label)
            axis.grid(options.show_grid, alpha=0.25)
            if bounds:
                axis.set_xlim(*bounds)
            self._format_time_axis(axis)
            legend_rect = self._apply_figure_legend(
                self.figure,
                legend_lines,
                legend_labels,
                options.legend,
            )
            self.figure.suptitle(options.title, y=0.985)
            self.figure.tight_layout(rect=legend_rect, pad=1.2)
            if not baseline_count and not event_tags:
                axis.text(
                    0.5,
                    0.5,
                    "No non-zero values in the visible range",
                    transform=axis.transAxes,
                    ha="center",
                    va="center",
                )
        elif options.chart_mode == CHART_MODE_PAIRED and groups:
            unit_groups = list(groups.items())
            pairs = [
                unit_groups[index : index + 2]
                for index in range(0, len(unit_groups), 2)
            ]
            axes_value = self.figure.subplots(
                nrows=len(pairs),
                ncols=1,
                sharex=True,
                squeeze=False,
            )
            base_axes = [row[0] for row in axes_value]
            series_index = 0
            figure_legend_lines = []
            figure_legend_labels = []
            for base_axis, pair in zip(base_axes, pairs):
                for unit_index, (unit, unit_tags) in enumerate(pair):
                    axis = base_axis if unit_index == 0 else base_axis.twinx()
                    axis_color = colors[series_index % len(colors)]
                    for tag in unit_tags:
                        times, values = series[tag.key]
                        if not times:
                            continue
                        line = self._draw_series(
                            axis, tag, times, values,
                            linewidth=options.line_width,
                            marker=marker,
                            color=colors[series_index % len(colors)],
                            linestyle=line_style(series_index, options.vary_line_styles),
                            connect_discontinuities=options.connect_discontinuities,
                            show_rolling_average=options.show_rolling_average,
                            rolling_average_samples=options.rolling_average_samples,
                        )
                        if line is None:
                            continue
                        figure_legend_lines.append(line)
                        figure_legend_labels.append(tag.tag)
                        point_count += len(times)
                        series_index += 1
                    axis.set_ylabel(unit, color=axis_color)
                    axis.tick_params(axis="y", colors=axis_color, labelsize=8)
                    axis.spines[
                        "left" if unit_index == 0 else "right"
                    ].set_color(axis_color)
                    if unit_index == 0:
                        axis.grid(options.show_grid, alpha=0.25)
                    else:
                        axis.grid(False)
                    if bounds:
                        axis.set_xlim(*bounds)
                for tag in event_tags:
                    style_index = selected_style_indexes[tag.key]
                    line, event_count = self._draw_event_tag(
                        base_axis,
                        tag,
                        series,
                        events,
                        bounds,
                        linewidth=options.line_width,
                        marker=marker,
                        color=colors[style_index % len(colors)],
                        linestyle=line_style(
                            style_index,
                            options.vary_line_styles,
                        ),
                        show_labels=(
                            not tag.numeric and base_axis is base_axes[0]
                        ),
                    )
                    if line is not None:
                        if tag.tag not in figure_legend_labels:
                            figure_legend_lines.append(line)
                            figure_legend_labels.append(tag.tag)
                        point_count += event_count
                self._format_time_axis(base_axis)
            base_axes[-1].set_xlabel(options.x_label)
            legend_rect = self._apply_figure_legend(
                self.figure,
                figure_legend_lines,
                figure_legend_labels,
                options.legend,
            )
            self.figure.suptitle(options.title, y=0.985)
            self.figure.tight_layout(
                rect=legend_rect,
                h_pad=1.0,
            )
        elif groups:
            axes_value = self.figure.subplots(
                nrows=len(groups),
                ncols=1,
                sharex=True,
                squeeze=False,
            )
            axes = [row[0] for row in axes_value]
            series_index = 0
            for axis, (unit, unit_tags) in zip(axes, groups.items()):
                for tag in unit_tags:
                    times, values = series[tag.key]
                    if not times:
                        continue
                    self._draw_series(
                        axis, tag, times, values,
                        linewidth=options.line_width,
                        marker=marker,
                        color=colors[series_index % len(colors)],
                        linestyle=line_style(series_index, options.vary_line_styles),
                        connect_discontinuities=options.connect_discontinuities,
                        show_rolling_average=options.show_rolling_average,
                        rolling_average_samples=options.rolling_average_samples,
                    )
                    point_count += len(times)
                    series_index += 1
                for tag in event_tags:
                    style_index = selected_style_indexes[tag.key]
                    _line, event_count = self._draw_event_tag(
                        axis,
                        tag,
                        series,
                        events,
                        bounds,
                        linewidth=options.line_width,
                        marker=marker,
                        color=colors[style_index % len(colors)],
                        linestyle=line_style(
                            style_index,
                            options.vary_line_styles,
                        ),
                        show_labels=(not tag.numeric and axis is axes[0]),
                    )
                    point_count += event_count
                axis.set_ylabel(unit)
                axis.grid(options.show_grid, alpha=0.25)
                if bounds:
                    axis.set_xlim(*bounds)
                self._format_time_axis(axis)
                self._apply_legend(axis, options.legend)
            axes[-1].set_xlabel(options.x_label)
            self.figure.suptitle(options.title, y=0.985)
            self.figure.tight_layout(
                rect=(0.02, 0.03, 0.98, 0.95),
                h_pad=2.0 if options.legend == "Bottom" else 1.0,
            )
        elif event_tags:
            axis = self.figure.add_subplot(111)
            legend_lines = []
            legend_labels = []
            for tag in event_tags:
                style_index = selected_style_indexes[tag.key]
                line, event_count = self._draw_event_tag(
                    axis,
                    tag,
                    series,
                    events,
                    bounds,
                    linewidth=options.line_width,
                    marker=marker,
                    color=colors[style_index % len(colors)],
                    linestyle=line_style(
                        style_index,
                        options.vary_line_styles,
                    ),
                    show_labels=not tag.numeric,
                )
                if line is not None:
                    legend_lines.append(line)
                    legend_labels.append(tag.tag)
                    point_count += event_count
            axis.set_ylim(0, 1)
            axis.set_yticks([])
            axis.set_ylabel("Events")
            axis.set_xlabel(options.x_label)
            axis.grid(options.show_grid, axis="x", alpha=0.25)
            if bounds:
                axis.set_xlim(*bounds)
            self._format_time_axis(axis)
            legend_rect = self._apply_figure_legend(
                self.figure,
                legend_lines,
                legend_labels,
                options.legend,
            )
            self.figure.suptitle(options.title, y=0.985)
            self.figure.tight_layout(rect=legend_rect, pad=1.2)
        else:
            axis = self.figure.add_subplot(111)
            axis.text(
                0.5,
                0.5,
                "Select one or more variables",
                transform=axis.transAxes,
                ha="center",
                va="center",
            )
            axis.set_title(options.title)
            axis.set_xlabel(options.x_label)
            self.figure.tight_layout()
        self.canvas.draw_idle()
        range_text = (
            f"{bounds[0]:%Y-%m-%d %H:%M} → {bounds[1]:%Y-%m-%d %H:%M}"
            if bounds
            else ""
        )
        self.python_range_text_var.set(range_text or "No time range available")
        mode_label = {
            CHART_MODE_SEPARATE: "unit panels",
            CHART_MODE_PAIRED: "paired panels",
            CHART_MODE_INDEXED: "indexed overlay",
        }[options.chart_mode]
        self.status_var.set(
            f"Python: {len(selected):,} variable(s) • {mode_label} • "
            f"{point_count:,} values • X range "
            f"{options.x_start * 100:.0f}%–{options.x_end * 100:.0f}%"
            + (f"; omitted {omitted} at the readability limit" if omitted else "")
        )
        self._sync_footer_status()

    def _update_excel_preview(self) -> None:
        """Render a preview with the same two-axis grouping used by Excel export."""
        self._excel_update_after_id = None
        selected = self._excel_selected()
        options = self._current_excel_options()
        self.excel_options = options
        self._sync_excel_layout_controls(options.layout)
        self.on_excel_selection_changed(selected)
        self.on_excel_options_changed(options)
        series = plot_series(self.rows, selected)
        groups = excel_chart_groups(
            selected,
            options,
            self._series_styles(),
        )
        signature = (
            options.layout,
            tuple(tag.key for tag in selected),
            options.primary_unit,
            options.secondary_unit,
        )
        if signature != self._excel_preview_signature:
            self._excel_preview_page = 0
            self._excel_preview_signature = signature
        page_size = 2
        page_count = max(1, math.ceil(len(groups) / page_size))
        self._excel_preview_page = min(
            self._excel_preview_page,
            page_count - 1,
        )
        page_start = self._excel_preview_page * page_size
        visible_groups = groups[page_start : page_start + page_size]
        page_end = page_start + len(visible_groups)
        self.excel_page_var.set(
            (
                f"Charts {page_start + 1}–{page_end} of {len(groups)}"
                if len(groups) > page_size
                else (
                    f"{len(groups)} chart(s)"
                    if groups
                    else "No charts"
                )
            )
        )
        self.excel_previous_button.configure(
            state=(
                "normal"
                if self._excel_preview_page > 0
                else "disabled"
            )
        )
        self.excel_next_button.configure(
            state=(
                "normal"
                if self._excel_preview_page < page_count - 1
                else "disabled"
            )
        )
        page_controls = (
            self.excel_previous_button,
            self.excel_page_label,
            self.excel_next_button,
        )
        for control in page_controls:
            if len(groups) > page_size:
                control.grid()
            else:
                control.grid_remove()
        self.excel_figure.clear()
        bounds = _time_bounds(
            series,
            options.x_start,
            options.x_end,
            self.range_start,
            self.range_end,
        )
        colors = palette_colors(options.palette)
        marker = _MARKERS[options.marker]
        point_count = sum(
            len(series[tag.key][0])
            for tag in selected
        )
        style_indexes = {
            tag.key: index
            for index, tag in enumerate(selected)
        }
        if groups:
            axes_value = self.excel_figure.subplots(
                nrows=len(visible_groups),
                ncols=1,
                squeeze=False,
            )
            axes = [row[0] for row in axes_value]
            for axis, group in zip(axes, visible_groups):
                legend_lines = []
                legend_labels = []
                for tag in group.primary_tags:
                    times, values = series[tag.key]
                    if not times:
                        continue
                    if options.layout == EXCEL_LAYOUT_INDEXED:
                        times, values = self._visible_series(
                            times,
                            values,
                            bounds,
                        )
                        values, baseline = indexed_values(values)
                        if baseline is None:
                            continue
                    style_index = style_indexes[tag.key]
                    line = self._draw_series(
                        axis, tag, times, values,
                        color=colors[style_index % len(colors)],
                        linewidth=options.line_width,
                        marker=marker,
                        linestyle=line_style(style_index, options.vary_line_styles),
                    )
                    if line is None:
                        continue
                    legend_lines.append(line)
                    legend_labels.append(tag.tag)
                axis.set_ylabel(group.primary_unit)
                axis.grid(options.show_grid, color="#D9E2F3", alpha=0.8)
                secondary_axis = None
                if group.secondary_tags:
                    secondary_axis = axis.twinx()
                    for tag in group.secondary_tags:
                        times, values = series[tag.key]
                        if not times:
                            continue
                        style_index = style_indexes[tag.key]
                        line = self._draw_series(
                            secondary_axis, tag, times, values,
                            color=colors[style_index % len(colors)],
                            linewidth=options.line_width,
                            marker=marker,
                            linestyle=line_style(style_index, options.vary_line_styles),
                        )
                        if line is None:
                            continue
                        legend_lines.append(line)
                        legend_labels.append(tag.tag)
                    secondary_axis.set_ylabel(group.secondary_unit or "Value")
                    secondary_axis.grid(False)
                axis.set_title(group.title, fontsize=10, pad=8)
                axis.set_xlabel(options.x_label)
                if bounds:
                    axis.set_xlim(*bounds)
                    if secondary_axis is not None:
                        secondary_axis.set_xlim(*bounds)
                self._format_time_axis(axis)
                self._apply_legend(
                    axis,
                    options.legend,
                    handles=legend_lines,
                    labels=legend_labels,
                )
            self.excel_figure.tight_layout(
                pad=1.3,
                h_pad=3.0 if options.legend == "Bottom" else 1.5,
            )
        else:
            axis = self.excel_figure.add_subplot(111)
            axis.text(
                0.5,
                0.5,
                "Select variables for the Excel workbook",
                transform=axis.transAxes,
                ha="center",
                va="center",
            )
            axis.set_title(options.title_prefix)
            self.excel_figure.tight_layout()
        self.excel_canvas.draw_idle()
        range_text = (
            f"{bounds[0]:%Y-%m-%d %H:%M} → {bounds[1]:%Y-%m-%d %H:%M}"
            if bounds
            else ""
        )
        self.excel_range_text_var.set(range_text or "No time range available")
        self.excel_status_var.set(
            f"Excel preview: {len(selected):,} variable(s) • {len(groups):,} chart(s) • "
            f"{point_count:,} preview values • export {options.chart_width:g} × "
            f"{options.chart_height:g} cm • ≤ {options.point_budget:,} chart points"
        )
        self._sync_footer_status()

    def _save_python_chart(self) -> None:
        """Save the current Python figure as a portable report image."""
        if self._update_after_id is not None:
            self.after_cancel(self._update_after_id)
            self._update_after_id = None
        self._update_plot()
        destination = filedialog.asksaveasfilename(
            parent=self,
            title="Save Python chart",
            defaultextension=".png",
            filetypes=(
                ("PNG image", "*.png"),
                ("SVG vector image", "*.svg"),
                ("PDF document", "*.pdf"),
            ),
        )
        if not destination:
            return
        path = Path(destination)
        try:
            self.figure.savefig(
                path,
                dpi=self.python_options.export_dpi,
                transparent=self.python_options.transparent_background,
                bbox_inches="tight",
            )
        except Exception as exc:
            messagebox.showerror(
                "Save chart",
                f"Could not save the chart:\n{exc}",
                parent=self,
            )
            return
        messagebox.showinfo(
            "Save chart",
            f"Saved the Python chart to:\n{path}",
            parent=self,
        )

    def apply_pending_updates(self) -> None:
        """Commit delayed control changes before an export or another external action."""
        if self._update_after_id is not None:
            self.after_cancel(self._update_after_id)
            self._update_after_id = None
        if self._excel_update_after_id is not None:
            self.after_cancel(self._excel_update_after_id)
            self._excel_update_after_id = None
        self._update_plot()
        self._update_excel_preview()

    def destroy(self) -> None:
        for after_id in (
            self._update_after_id,
            self._excel_update_after_id,
        ):
            if after_id is not None:
                try:
                    self.after_cancel(after_id)
                except tk.TclError:
                    pass
        self._update_after_id = None
        self._excel_update_after_id = None
        for canvas in (
            getattr(self, "canvas", None),
            getattr(self, "excel_canvas", None),
        ):
            idle_draw_id = getattr(canvas, "_idle_draw_id", None)
            if idle_draw_id is not None:
                try:
                    canvas.get_tk_widget().after_cancel(idle_draw_id)
                except tk.TclError:
                    pass
                canvas._idle_draw_id = None
        super().destroy()
