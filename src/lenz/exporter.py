from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import heapq
import math
from pathlib import Path
from typing import Callable, Mapping, Sequence
from uuid import uuid4

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.chart import LineChart, Reference
from openpyxl.chart.axis import TextAxis
from openpyxl.chart.data_source import (
    AxDataSource,
    NumData,
    NumVal,
    StrData,
    StrRef,
    StrVal,
)
from openpyxl.chart.error_bar import ErrorBars
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.chart.text import RichText
from openpyxl.drawing.text import Font as DrawingFont
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.xml.functions import fromstring

from .config import (
    EXCEL_DATA_ROWS_PER_SHEET,
    FETCH_BATCH_SIZE,
    MAX_EXCEL_EXPORT_ROWS,
)
from .database import HistorianRepository, OUTPUT_COLUMNS
from .models import (
    CONDITION_MATCH_ANY,
    QueryRequest,
    QuerySummary,
    TagIdentity,
    normalize_condition_match_mode,
)
from .trend_controls import trend_interval_label
from .formulas import (
    FormulaDefinition,
    PLOT_STYLE_LINE,
    PLOT_STYLE_POINTS,
    PLOT_STYLE_VERTICAL,
    evaluate_formula,
    normalize_plot_style,
)
from .plotting import (
    EXCEL_CHART_MAX_POINTS,
    EXCEL_CHART_MIN_POINTS,
    EXCEL_LAYOUT_INDEXED,
    EXCEL_LAYOUT_PAIRED,
    EXCEL_LAYOUT_SEPARATE,
    ExcelPlotOptions,
    excel_chart_groups,
    normalized_fraction_range,
    palette_colors,
)


EXCEL_SERIES_PER_CHART = 12
EXCEL_MAX_CELL_TEXT_LENGTH = 32_767
EXCEL_MAX_COLUMNS = 16_384


@dataclass(frozen=True)
class ChartSample:
    wide_sheet_row: int
    timestamp: datetime
    values: tuple[object, ...]


@dataclass
class _SampleBucket:
    first: ChartSample | None = None
    last: ChartSample | None = None
    minima: list[tuple[float, ChartSample] | None] = field(default_factory=list)
    maxima: list[tuple[float, ChartSample] | None] = field(default_factory=list)
    first_nonzero: list[ChartSample | None] = field(default_factory=list)

    def add(self, sample: ChartSample) -> None:
        if self.first is None:
            self.first = sample
        self.last = sample
        if not self.minima:
            self.minima = [None] * len(sample.values)
            self.maxima = [None] * len(sample.values)
            self.first_nonzero = [None] * len(sample.values)
        for index, raw_value in enumerate(sample.values):
            try:
                value = float(raw_value)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(value):
                continue
            if self.minima[index] is None or value < self.minima[index][0]:
                self.minima[index] = (value, sample)
            if self.maxima[index] is None or value > self.maxima[index][0]:
                self.maxima[index] = (value, sample)
            if value != 0 and self.first_nonzero[index] is None:
                self.first_nonzero[index] = sample

    def candidates(self) -> tuple[ChartSample, ...]:
        rows = {
            sample.wide_sheet_row: sample
            for sample in (
                self.first,
                self.last,
                *(item[1] for item in self.minima if item is not None),
                *(item[1] for item in self.maxima if item is not None),
                *(sample for sample in self.first_nonzero if sample is not None),
            )
            if sample is not None
        }
        return tuple(rows[index] for index in sorted(rows))


class FullRangeChartSampler:
    """Bounded streaming sampler that retains local extrema and date endpoints."""

    def __init__(
        self,
        start: datetime,
        end: datetime,
        series_count: int,
        point_budget: int,
        expected_rows: int,
    ) -> None:
        self.start = start
        self.end = end
        self.point_budget = max(1, int(point_budget))
        # The caller's row estimate can legitimately double-count timestamps
        # shared by historian and additional data. Buffer up to the real point
        # budget and switch to extrema sampling only when the streamed union
        # actually exceeds it.
        self.keep_all = True
        candidates_per_bucket = max(2, 2 + 3 * max(1, series_count))
        self.bucket_count = max(1, self.point_budget // candidates_per_bucket)
        self.buckets = [_SampleBucket() for _index in range(self.bucket_count)]
        self.all_rows: list[ChartSample] = []
        self.input_rows = 0

    def _add_to_bucket(self, sample: ChartSample) -> None:
        span_seconds = max(0.0, (self.end - self.start).total_seconds())
        if span_seconds == 0:
            bucket_index = 0
        else:
            fraction = (sample.timestamp - self.start).total_seconds() / span_seconds
            bucket_index = min(
                self.bucket_count - 1,
                max(0, int(fraction * self.bucket_count)),
            )
        self.buckets[bucket_index].add(sample)

    def add(
        self,
        wide_sheet_row: int,
        timestamp: datetime,
        values: Sequence[object],
    ) -> None:
        sample = ChartSample(wide_sheet_row, timestamp, tuple(values))
        self.input_rows += 1
        if self.keep_all:
            if len(self.all_rows) < self.point_budget:
                self.all_rows.append(sample)
                return
            self.keep_all = False
            buffered_rows = (*self.all_rows, sample)
            self.all_rows.clear()
            for buffered_sample in buffered_rows:
                self._add_to_bucket(buffered_sample)
            return
        self._add_to_bucket(sample)

    def samples(self) -> tuple[ChartSample, ...]:
        if self.keep_all:
            return tuple(self.all_rows[: self.point_budget])
        rows: dict[int, ChartSample] = {}
        for bucket in self.buckets:
            for sample in bucket.candidates():
                rows[sample.wide_sheet_row] = sample
        ordered = [rows[index] for index in sorted(rows)]
        return tuple(ordered[: self.point_budget])


def _excel_safe(value):
    """Keep imported text from being interpreted as an Excel formula."""
    if isinstance(value, str):
        if len(value) > EXCEL_MAX_CELL_TEXT_LENGTH:
            raise ValueError(
                "Excel cells can contain at most "
                f"{EXCEL_MAX_CELL_TEXT_LENGTH:,} characters; one export value "
                f"contains {len(value):,}."
            )
        if value.startswith(("=", "+", "-", "@")):
            value = "'" + value
            if len(value) > EXCEL_MAX_CELL_TEXT_LENGTH:
                raise ValueError(
                    "Excel cells can contain at most "
                    f"{EXCEL_MAX_CELL_TEXT_LENGTH:,} characters after formula-safe "
                    "escaping."
                )
    return value


def chart_text_properties(
    *,
    font_size: int = 900,
    color: str = "475569",
) -> RichText:
    return RichText.from_tree(
        fromstring(
            f"""
            <txPr xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
              <a:bodyPr wrap="square"><a:spAutoFit /></a:bodyPr>
              <a:lstStyle />
              <a:p>
                <a:pPr>
                  <a:defRPr sz="{font_size}">
                    <a:solidFill><a:srgbClr val="{color}" /></a:solidFill>
                    <a:latin typeface="Aptos" />
                  </a:defRPr>
                </a:pPr>
                <a:endParaRPr lang="en-US" />
              </a:p>
            </txPr>
            """
        )
    )


def style_chart_axis(axis) -> None:
    axis.spPr = GraphicalProperties()
    axis.spPr.line.solidFill = "CBD5E1"
    axis.spPr.line.width = 9_525
    if axis.majorGridlines is not None:
        axis.majorGridlines.spPr = GraphicalProperties()
        axis.majorGridlines.spPr.line.solidFill = "E2E8F0"
        axis.majorGridlines.spPr.line.width = 6_350


def style_chart_title(chart) -> None:
    """Keep Excel chart titles compact and subordinate to the data."""
    if chart.title is None or chart.title.tx is None:
        return
    paragraph = chart.title.tx.rich.p[0]
    paragraph.pPr.defRPr.sz = 1_400
    paragraph.pPr.defRPr.b = True
    paragraph.pPr.defRPr.solidFill = "1E293B"
    paragraph.pPr.defRPr.latin = DrawingFont(typeface="Aptos Display")


def engineering_number_format(unit: str) -> str:
    """Choose a concise editable Excel axis format from the engineering unit."""
    normalized = unit.strip().upper()
    if normalized == "%" or "PERCENT" in normalized:
        return "0.0"
    if "DEG" in normalized or normalized in {"°C", "°F"}:
        return "0.0"
    if any(
        token in normalized
        for token in ("PSI", "BAR", "KPA", "MPA", "INH2O")
    ):
        return "#,##0.00"
    if any(
        token in normalized
        for token in ("LBS/HR", "LB/HR", "KG/HR", "GPM", "SCFM", "ACFM")
    ):
        return "#,##0"
    if normalized.startswith("INDEX"):
        return "0.0"
    return "#,##0.00"


def export_to_excel(
    repository: HistorianRepository,
    request: QueryRequest,
    summary: QuerySummary,
    destination: Path,
    progress: Callable[[int], None] | None = None,
    *,
    plot_tags: Sequence[TagIdentity] = (),
    plot_chart_mode: str = "separate",
    excel_options: ExcelPlotOptions | None = None,
    formula_definitions: Sequence[FormulaDefinition] = (),
    additional_tags: Sequence[TagIdentity] = (),
    additional_rows: Sequence[Sequence[object]] = (),
    base_rows: Sequence[Sequence[object]] | None = None,
    series_styles: Mapping[tuple[str, str, str], str] | None = None,
) -> int:
    base_result_rows = (
        summary.result_rows
        if base_rows is None
        else len(base_rows)
    )
    combined_result_rows = base_result_rows + len(additional_rows)
    if combined_result_rows > MAX_EXCEL_EXPORT_ROWS:
        raise ValueError(
            f"This result has {combined_result_rows:,} rows. LENZ limits one Excel export "
            f"to {MAX_EXCEL_EXPORT_ROWS:,} rows; narrow the date range or tags."
        )
    if not additional_rows and summary.matching_timestamps > EXCEL_DATA_ROWS_PER_SHEET:
        raise ValueError(
            f"This result has {summary.matching_timestamps:,} matching timestamps. "
            "Excel's Wide Data sheet can hold at most "
            f"{EXCEL_DATA_ROWS_PER_SHEET:,}; narrow the date range."
        )
    if excel_options is None:
        excel_options = ExcelPlotOptions(
            layout=(
                EXCEL_LAYOUT_PAIRED
                if plot_chart_mode == "combined"
                else EXCEL_LAYOUT_SEPARATE
            )
        )

    calculated_tags = tuple(item.identity for item in formula_definitions)
    wide_tags = (*request.selected_tags, *additional_tags, *calculated_tags)
    wide_column_count = 1 + len(wide_tags)
    if wide_column_count > EXCEL_MAX_COLUMNS:
        raise ValueError(
            f"Wide Data would need {wide_column_count:,} columns, but Excel supports "
            f"at most {EXCEL_MAX_COLUMNS:,}. Reduce the exported tags or calculated values."
        )
    wide_positions = {
        (tag.server, tag.map_name, tag.tag): position
        for position, tag in enumerate(wide_tags, start=1)
    }
    selected_plot_tags = tuple(
        tag
        for tag in plot_tags
        if tag.numeric and tag.key in wide_positions
    )
    chart_data_column_count = 3 + len(selected_plot_tags) * (
        2 if excel_options.layout == EXCEL_LAYOUT_INDEXED else 1
    )
    if selected_plot_tags and chart_data_column_count > EXCEL_MAX_COLUMNS:
        raise ValueError(
            f"Chart Data would need {chart_data_column_count:,} columns, but Excel "
            f"supports at most {EXCEL_MAX_COLUMNS:,}. Reduce the plotted tags."
        )

    additional_timestamp_count = len(
        {
            row[0]
            for row in additional_rows
            if row and isinstance(row[0], datetime)
        }
    )
    base_timestamp_count = (
        summary.matching_timestamps
        if base_rows is None
        else len(
            {
                row[0]
                for row in base_rows
                if row and isinstance(row[0], datetime)
            }
        )
    )
    estimated_matching_timestamps = (
        base_timestamp_count + additional_timestamp_count
    )

    preflight_texts = [
        repository.source.label,
        (
            "Live read-only Aspen IP.21"
            if repository.source.kind == "live-ip21"
            else str(repository.source.path)
        ),
        ", ".join(tag.tag for tag in plot_tags) if plot_tags else "None selected",
        *(
            f"{tag.tag} [{tag.server} | {tag.map_name}]"
            for tag in wide_tags
        ),
    ]
    for tag in wide_tags:
        preflight_texts.extend(
            (
                tag.tag,
                tag.server,
                tag.map_name,
                tag.units,
                tag.area,
                tag.description,
            )
        )
    for condition in request.conditions:
        preflight_texts.extend(
            (
                condition.identity.tag,
                condition.identity.server,
                condition.identity.map_name,
            )
        )
    for definition in formula_definitions:
        preflight_texts.extend(
            (
                definition.name,
                definition.expression,
                definition.units,
                "; ".join(
                    f"{item.symbol} = {item.identity.display}"
                    for item in definition.variables
                ),
            )
        )
    for value in preflight_texts:
        _excel_safe(value)

    workbook = Workbook(write_only=True)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_destination = destination.with_name(
        f".{destination.name}.{uuid4().hex}.tmp"
    )

    def set_sheet_layout(
        sheet,
        widths: Sequence[float],
        *,
        freeze_panes: str | None = "A2",
    ) -> None:
        for column_index, width in enumerate(widths, start=1):
            sheet.column_dimensions[get_column_letter(column_index)].width = width
        sheet.sheet_view.zoomScale = 90
        if freeze_panes:
            sheet.freeze_panes = freeze_panes
        sheet.row_dimensions[1].height = 30

    def heading(sheet, values):
        cells = []
        for value in values:
            cell = WriteOnlyCell(sheet, value=_excel_safe(value))
            cell.font = Font(name="Segoe UI", bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="12324A")
            cell.alignment = Alignment(
                vertical="center",
                wrap_text=True,
            )
            cells.append(cell)
        sheet.append(cells)

    metadata = workbook.create_sheet("Query Details")
    set_sheet_layout(metadata, [34, 110])

    def append_safe(sheet, values: Sequence[object]) -> None:
        sheet.append([_excel_safe(value) for value in values])

    def write_metadata(combined_matching_timestamps: int) -> None:
        heading(
            metadata,
            [
                "LENZ Historian Export",
                datetime.now().isoformat(timespec="seconds"),
            ],
        )
        append_safe(metadata, ["Source", repository.source.label])
        append_safe(
            metadata,
            [
                "Connection",
                "Live read-only Aspen IP.21"
                if repository.source.kind == "live-ip21"
                else str(repository.source.path),
            ],
        )
        append_safe(metadata, ["Start", request.start.isoformat(sep=" ")])
        append_safe(metadata, ["End", request.end.isoformat(sep=" ")])
        append_safe(metadata, ["Result rows", combined_result_rows])
        append_safe(metadata, ["Matching timestamps", combined_matching_timestamps])
        append_safe(
            metadata,
            [
                "Editable Excel plot variables",
                ", ".join(tag.tag for tag in plot_tags)
                if plot_tags
                else "None selected",
            ],
        )
        append_safe(
            metadata,
            [
                "Excel plot layout",
                (
                    "Indexed overlay (first visible value = 100)"
                    if excel_options.layout == EXCEL_LAYOUT_INDEXED
                    else (
                        "Paired primary and secondary unit axes"
                        if excel_options.layout == EXCEL_LAYOUT_PAIRED
                        else "Separate charts by unit"
                    )
                ),
            ],
        )
        append_safe(
            metadata,
            [
                "Excel plot visible range",
                f"{excel_options.x_start * 100:.0f}% through "
                f"{excel_options.x_end * 100:.0f}% of the requested time span",
            ],
        )
        append_safe(
            metadata,
            [
                "Excel chart point budget",
                min(
                    EXCEL_CHART_MAX_POINTS,
                    max(EXCEL_CHART_MIN_POINTS, excel_options.point_budget),
                ),
            ],
        )
        append_safe(
            metadata,
            [
                "Excel plot styling",
                (
                    f"{excel_options.palette} palette; "
                    f"{excel_options.line_width:g} pt lines; "
                    f"{excel_options.marker} markers; "
                    f"{'varied' if excel_options.vary_line_styles else 'solid'} "
                    f"line patterns; {excel_options.legend} legend; "
                    f"{excel_options.chart_width:g} × "
                    f"{excel_options.chart_height:g} cm"
                ),
            ],
        )
        append_safe(
            metadata,
            [
                "Detailed Raw Data audit sheet",
                "Included" if excel_options.include_raw_data else "Omitted",
            ],
        )
        append_safe(metadata, [])
        append_safe(metadata, [])
        note_label = WriteOnlyCell(metadata, value=_excel_safe("Notes"))
        note_label.font = Font(name="Segoe UI", bold=True, color="12324A")
        note_cell = WriteOnlyCell(
            metadata,
            value=_excel_safe(
                (
                    "Raw Data contains the original long-format values and source times. "
                    if excel_options.include_raw_data
                    else "The optional Raw Data audit sheet was not included. "
                )
                + "Use Wide Data when charting several tags against one timestamp. "
                "Chart Data is a hidden, formula-linked, full-range sample used by "
                "the native Excel charts; for long ranges it preserves endpoints "
                "and local extrema. "
                "Tag Dictionary and Conditions preserve exact source identities. "
                "Imported files and manual datasets are one-time data from this "
                "LENZ window. Source Time preserves each original value "
                "timestamp; when several values align to one minute, Wide Data uses "
                "the latest Source Time."
            ),
        )
        note_cell.alignment = Alignment(vertical="top", wrap_text=True)
        metadata.append([note_label, note_cell])
        metadata.row_dimensions[16].height = 60
        append_safe(
            metadata,
            ["Data interval", trend_interval_label(request.sample_seconds)],
        )
        append_safe(
            metadata,
            [
                "Same-time condition logic",
                (
                    "Any condition (OR)"
                    if normalize_condition_match_mode(request.condition_match_mode)
                    == CONDITION_MATCH_ANY
                    else "All conditions (AND)"
                ),
            ],
        )

    tag_dictionary = workbook.create_sheet("Tag Dictionary")
    set_sheet_layout(tag_dictionary, [20, 18, 22, 14, 32, 44, 18])
    heading(
        tag_dictionary,
        ["Tag", "Server", "Map", "Unit", "Area", "Description", "Wide Data column"],
    )
    for position, tag in enumerate(wide_tags, start=2):
        tag_dictionary.append(
            [
                _excel_safe(tag.tag),
                _excel_safe(tag.server),
                _excel_safe(tag.map_name),
                _excel_safe(tag.units),
                _excel_safe(tag.area),
                _excel_safe(tag.description),
                position,
            ]
        )

    conditions_sheet = workbook.create_sheet("Conditions")
    set_sheet_layout(conditions_sheet, [20, 18, 22, 12, 12, 50])
    heading(
        conditions_sheet,
        ["Tag", "Server", "Map", "Operator", "Value", "Meaning"],
    )
    if request.conditions:
        condition_meaning = (
            "At least one condition must be true at the exact same timestamp."
            if normalize_condition_match_mode(request.condition_match_mode)
            == CONDITION_MATCH_ANY
            else "All conditions must be true at the exact same timestamp."
        )
        for condition in request.conditions:
            conditions_sheet.append(
                [
                    _excel_safe(condition.identity.tag),
                    _excel_safe(condition.identity.server),
                    _excel_safe(condition.identity.map_name),
                    condition.operator,
                    condition.value,
                    condition_meaning,
                ]
            )
    else:
        conditions_sheet.append(
            ["None", "", "", "", "", "No timestamp condition was applied."]
        )

    if formula_definitions:
        formula_sheet = workbook.create_sheet("Formulas")
        set_sheet_layout(formula_sheet, [22, 48, 18, 16, 70])
        heading(
            formula_sheet,
            ["Calculated value", "Expression", "Output units", "Plot style", "Variables"],
        )
        for definition in formula_definitions:
            formula_sheet.append(
                [
                    _excel_safe(definition.name),
                    _excel_safe(definition.expression),
                    _excel_safe(definition.units),
                    _excel_safe(normalize_plot_style(definition.plot_style)),
                    _excel_safe(
                        "; ".join(
                            f"{item.symbol} = {item.identity.display}"
                            for item in definition.variables
                        )
                    ),
                ]
            )

    sheet_number = 0
    rows_on_sheet = 0
    total_rows = 0
    data_sheet = None

    def next_sheet():
        nonlocal sheet_number, rows_on_sheet, data_sheet
        sheet_number += 1
        title = "Raw Data" if sheet_number == 1 else f"Raw Data {sheet_number}"
        data_sheet = workbook.create_sheet(title)
        set_sheet_layout(
            data_sheet,
            [20, 18, 16, 14, 30, 44, 18, 24, 20],
        )
        heading(data_sheet, list(OUTPUT_COLUMNS))
        rows_on_sheet = 0

    if excel_options.include_raw_data:
        next_sheet()
    wide_sheet = workbook.create_sheet("Wide Data")
    set_sheet_layout(
        wide_sheet,
        [20] + [32] * len(wide_tags),
    )
    wide_headers = ["Timestamp"] + [
        f"{tag.tag} [{tag.server} | {tag.map_name}]"
        for tag in wide_tags
    ]
    heading(wide_sheet, wide_headers)
    x_start, x_end = normalized_fraction_range(
        excel_options.x_start,
        excel_options.x_end,
    )
    request_span = request.end - request.start
    chart_range_start = request.start + request_span * x_start
    chart_range_end = request.start + request_span * x_end
    requested_range_rows = 0
    chart_sampler = (
        FullRangeChartSampler(
            chart_range_start,
            chart_range_end,
            len(selected_plot_tags),
            min(
                EXCEL_CHART_MAX_POINTS,
                max(EXCEL_CHART_MIN_POINTS, excel_options.point_budget),
            ),
            estimated_matching_timestamps,
        )
        if selected_plot_tags
        else None
    )
    current_timestamp = None
    current_wide_row: list[object] | None = None
    wide_rows = 0
    matching_timestamps: set[object] = set()

    def append_wide_row(row: list[object]) -> None:
        nonlocal requested_range_rows, wide_rows
        if formula_definitions:
            values_by_key = {
                tag.key: row[position]
                for position, tag in enumerate(wide_tags, start=1)
                if position < len(row) and row[position] is not None
            }
            for definition in formula_definitions:
                try:
                    result = evaluate_formula(
                        definition,
                        {
                            variable.symbol: values_by_key[variable.identity.key]
                            for variable in definition.variables
                        },
                    )
                except (KeyError, TypeError, ValueError, ArithmeticError):
                    continue
                position = wide_positions[definition.identity.key]
                row[position] = result
                values_by_key[definition.identity.key] = result
        wide_sheet.append([_excel_safe(value) for value in row])
        wide_rows += 1
        wide_sheet_row = wide_rows + 1
        timestamp = row[0]
        in_chart_range = (
            isinstance(timestamp, datetime)
            and chart_range_start <= timestamp <= chart_range_end
        )
        if in_chart_range:
            requested_range_rows += 1
            if chart_sampler is not None:
                chart_sampler.add(
                    wide_sheet_row,
                    timestamp,
                    tuple(
                        row[wide_positions[tag.key]]
                        for tag in selected_plot_tags
                    ),
                )

    def repository_rows():
        if base_rows is not None:
            yield from sorted(base_rows, key=row_sort_key)
            return
        if not request.selected_tags:
            return
        with repository.stream(request) as cursor:
            while batch := cursor.fetchmany(FETCH_BATCH_SIZE):
                yield from batch

    def row_sort_key(row: Sequence[object]) -> tuple[object, str, str, str]:
        return row[0], str(row[6]), str(row[7]), str(row[1])

    try:
        source_rows = heapq.merge(
            repository_rows(),
            sorted(additional_rows, key=row_sort_key),
            key=row_sort_key,
        )
        for row in source_rows:
            row_values = list(row)
            row_key = (
                str(row_values[6]),
                str(row_values[7]),
                str(row_values[1]),
            )
            if row_key in wide_positions:
                selected_tag = wide_tags[wide_positions[row_key] - 1]
                if selected_tag.numeric:
                    try:
                        numeric_value = float(str(row_values[2]).replace(",", ""))
                        row_values[2] = (
                            numeric_value
                            if math.isfinite(numeric_value)
                            else str(row_values[2])
                        )
                    except (TypeError, ValueError):
                        pass
            timestamp = row_values[0]
            matching_timestamps.add(timestamp)
            if len(matching_timestamps) > EXCEL_DATA_ROWS_PER_SHEET:
                raise ValueError(
                    f"This result has more than {EXCEL_DATA_ROWS_PER_SHEET:,} "
                    "matching timestamps. Excel's Wide Data sheet can hold at most "
                    f"{EXCEL_DATA_ROWS_PER_SHEET:,}; narrow the date range."
                )
            if excel_options.include_raw_data:
                if rows_on_sheet >= EXCEL_DATA_ROWS_PER_SHEET:
                    next_sheet()
                data_sheet.append([_excel_safe(value) for value in row_values])
            if current_timestamp != timestamp:
                if current_wide_row is not None:
                    append_wide_row(current_wide_row)
                current_timestamp = timestamp
                current_wide_row = [timestamp] + [None] * len(wide_tags)
            position = wide_positions.get(row_key)
            if position is not None and current_wide_row is not None:
                current_wide_row[position] = row_values[2]
            if excel_options.include_raw_data:
                rows_on_sheet += 1
            total_rows += 1
            if progress and total_rows % FETCH_BATCH_SIZE == 0:
                progress(total_rows)
        if progress:
            progress(total_rows)
        if current_wide_row is not None:
            append_wide_row(current_wide_row)

        combined_matching_timestamps = len(matching_timestamps)
        write_metadata(combined_matching_timestamps)

        chart_samples = chart_sampler.samples() if chart_sampler is not None else ()
        if selected_plot_tags and wide_rows and chart_samples:
            indexed_layout = excel_options.layout == EXCEL_LAYOUT_INDEXED
            raw_first_column = 4
            indexed_first_column = raw_first_column + len(selected_plot_tags)
            baseline_rows: list[int | None] = []
            baseline_values: list[float | None] = []
            for value_index, _tag in enumerate(selected_plot_tags):
                baseline_row = None
                baseline_value = None
                for sample_index, sample in enumerate(chart_samples, start=2):
                    try:
                        baseline = float(sample.values[value_index])
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(baseline) and baseline != 0:
                        baseline_row = sample_index
                        baseline_value = baseline
                        break
                baseline_rows.append(baseline_row)
                baseline_values.append(baseline_value)
            chart_data_sheet = workbook.create_sheet("Chart Data")
            chart_data_sheet.sheet_state = "hidden"
            set_sheet_layout(
                chart_data_sheet,
                [20, 18, 14]
                + [32] * len(selected_plot_tags)
                + ([24] * len(selected_plot_tags) if indexed_layout else []),
            )
            heading(
                chart_data_sheet,
                [
                    "Timestamp",
                    "Time label",
                    "Wide Data row",
                    *[tag.tag for tag in selected_plot_tags],
                    *(
                        [
                            f"{tag.tag} (index)"
                            for tag in selected_plot_tags
                        ]
                        if indexed_layout
                        else []
                    ),
                ],
            )
            for output_row, sample in enumerate(chart_samples, start=2):
                timestamp_formula = (
                    f"='Wide Data'!$A${sample.wide_sheet_row}"
                )
                label_formula = f'=TEXT(A{output_row},"m/d h:mm")'
                value_formulas = []
                for tag in selected_plot_tags:
                    source_reference = (
                        f"'Wide Data'!${get_column_letter(wide_positions[tag.key] + 1)}"
                        f"${sample.wide_sheet_row}"
                    )
                    # A direct Excel reference to an empty cell recalculates to
                    # numeric zero.  Charts then plot missing sparse/event data
                    # at every sampled timestamp.  Use #N/A for non-numeric
                    # source cells so Excel reliably leaves a chart gap while
                    # preserving legitimate zero and negative values.
                    value_formulas.append(
                        f"=IF(ISNUMBER({source_reference}),"
                        f"{source_reference},NA())"
                    )
                index_formulas = []
                if indexed_layout:
                    for value_index, baseline_row in enumerate(baseline_rows):
                        raw_column = get_column_letter(
                            raw_first_column + value_index
                        )
                        index_formulas.append(
                            (
                                f"=IFERROR({raw_column}{output_row}/"
                                f"{raw_column}${baseline_row}*100,NA())"
                                if baseline_row is not None
                                else "=NA()"
                            )
                        )
                chart_data_sheet.append(
                    [
                        timestamp_formula,
                        label_formula,
                        sample.wide_sheet_row,
                        *value_formulas,
                        *index_formulas,
                    ]
                )

            plot_sheet = workbook.create_sheet("Plots")
            plot_sheet.sheet_view.showGridLines = False
            plot_sheet.sheet_view.zoomScale = 75
            plot_sheet.column_dimensions["A"].width = 40
            plot_sheet.column_dimensions["B"].width = 24
            for column in "CDEFGHIJKLMNOPQRSTUVWXY":
                plot_sheet.column_dimensions[column].width = 8
            plot_sheet.row_dimensions[1].height = 26
            plot_sheet.row_dimensions[2].height = 34
            heading(
                plot_sheet,
                ["Editable LENZ time-series plots", datetime.now().isoformat(timespec="seconds")],
            )
            plotted_rows = len(chart_samples)
            note = (
                f"Charts use {plotted_rows:,} linked rows in Chart Data "
                f"from {chart_range_start:%Y-%m-%d %H:%M} through "
                f"{chart_range_end:%Y-%m-%d %H:%M}. "
                "Chart Data formulas point to the original Wide Data rows. "
                "Double-click a chart in Excel to edit its series, axes, title, and formatting."
            )
            note += (
                " Layout: indexed overlay; each Index column divides its raw "
                "linked values by the first visible non-zero value and multiplies by 100."
                if indexed_layout
                else (
                    " Layout: paired primary and secondary y-axes; additional unit "
                    "groups are split into additional charts."
                    if excel_options.layout == EXCEL_LAYOUT_PAIRED
                    else " Layout: separate charts by unit."
                )
            )
            if requested_range_rows > plotted_rows:
                note += (
                    f" The selected range contains {requested_range_rows:,} timestamps; "
                    f"the {plotted_rows:,}-point full-range sample retains the "
                    "first/last values, local minima/maxima, and first non-zero "
                    "normalization baselines for workbook compatibility."
                )
            plot_sheet.append([_excel_safe(note)])
            chart_first_sheet_row = 2
            chart_last_sheet_row = len(chart_samples) + 1
            category_formula = (
                f"'Chart Data'!$B${chart_first_sheet_row}:"
                f"$B${chart_last_sheet_row}"
            )
            chart_groups = excel_chart_groups(
                selected_plot_tags,
                excel_options,
                series_styles,
            )
            sample_tag_indexes = {
                tag.key: index
                for index, tag in enumerate(selected_plot_tags)
            }
            def cache_series_values(series, tag: TagIdentity) -> None:
                value_index = sample_tag_indexes[tag.key]
                cached_values = [
                    sample.values[value_index]
                    for sample in chart_samples
                ]
                cached_points = []
                for index, raw_value in enumerate(cached_values):
                    try:
                        value = float(raw_value)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(value):
                        if indexed_layout:
                            baseline = baseline_values[value_index]
                            if baseline is None:
                                continue
                            value = value / baseline * 100.0
                        cached_points.append(NumVal(idx=index, v=value))
                series.val.numRef.numCache = NumData(
                    formatCode="General",
                    ptCount=len(cached_values),
                    pt=cached_points,
                )

            def set_time_categories(series) -> None:
                series.cat = AxDataSource(
                    strRef=StrRef(
                        f=category_formula,
                        strCache=StrData(
                            ptCount=len(chart_samples),
                            pt=[
                                StrVal(
                                    idx=index,
                                    v=sample.timestamp.strftime(
                                        "%m/%d %H:%M"
                                    ),
                                )
                                for index, sample in enumerate(chart_samples)
                            ],
                        ),
                    )
                )

            def set_axis_bounds(
                axis,
                tags: Sequence[TagIdentity],
                unit: str,
                *,
                indexed: bool = False,
            ) -> None:
                values: list[float] = []
                for tag in tags:
                    if (
                        normalize_plot_style(
                            (series_styles or {}).get(tag.key, PLOT_STYLE_LINE)
                        )
                        == PLOT_STYLE_VERTICAL
                        and len(tags) > 1
                    ):
                        continue
                    value_index = sample_tag_indexes[tag.key]
                    baseline = baseline_values[value_index]
                    for sample in chart_samples:
                        try:
                            value = float(sample.values[value_index])
                        except (TypeError, ValueError):
                            continue
                        if not math.isfinite(value):
                            continue
                        if indexed:
                            if baseline is None:
                                continue
                            value = value / baseline * 100.0
                        values.append(value)
                if not values:
                    return
                low = min(values)
                high = max(values)
                normalized_unit = unit.strip().upper()
                if (
                    (normalized_unit == "%" or "PERCENT" in normalized_unit)
                    and low >= 0
                    and high <= 100
                ):
                    axis.scaling.min = 0
                    axis.scaling.max = 100
                    return
                span = high - low
                padding = (
                    span * 0.06
                    if span > 0
                    else max(abs(high) * 0.06, 1.0)
                )
                axis.scaling.min = low - padding
                axis.scaling.max = high + padding

            excel_legend_positions = {
                "Best": "b",
                "Bottom": "b",
                "Right": "r",
                "Top": "t",
                "Left": "l",
            }
            line_width_emu = int(excel_options.line_width * 12_700)
            chart_colors = tuple(
                color.lstrip("#")
                for color in palette_colors(excel_options.palette)
            )
            tag_style_indexes = {
                tag.key: index
                for index, tag in enumerate(selected_plot_tags)
            }
            excel_dash_styles = (None, "dash", "dashDot", "sysDot")
            excel_markers = {
                "None": "none",
                "Circle": "circle",
                "Point": "dot",
                "Square": "square",
            }

            def style_series(series, tag: TagIdentity) -> None:
                style_index = tag_style_indexes[tag.key]
                series_color = chart_colors[style_index % len(chart_colors)]
                series.graphicalProperties.line.solidFill = series_color
                series.graphicalProperties.line.width = line_width_emu
                plot_style = normalize_plot_style(
                    (series_styles or {}).get(
                        tag.key,
                        next(
                            (
                                item.plot_style
                                for item in formula_definitions
                                if item.identity.key == tag.key
                            ),
                            PLOT_STYLE_LINE,
                        ),
                    )
                )
                if excel_options.vary_line_styles:
                    dash = excel_dash_styles[
                        style_index % len(excel_dash_styles)
                    ]
                    if dash is not None:
                        series.graphicalProperties.line.prstDash = dash
                marker_symbol = excel_markers.get(
                    excel_options.marker,
                    "none",
                )
                if plot_style == PLOT_STYLE_POINTS:
                    series.graphicalProperties.line.solidFill = None
                    series.graphicalProperties.line.noFill = True
                    marker_symbol = "circle"
                elif plot_style == PLOT_STYLE_VERTICAL:
                    series.graphicalProperties.line.solidFill = None
                    series.graphicalProperties.line.noFill = True
                    marker_symbol = "none"
                    error_properties = GraphicalProperties()
                    error_properties.line.solidFill = series_color
                    error_properties.line.width = line_width_emu
                    series.errBars = ErrorBars(
                        errDir="y",
                        errBarType="both",
                        errValType="fixedVal",
                        noEndCap=True,
                        # Error bars are clipped to the plot area, producing a
                        # full-height vertical event line at each data point.
                        val=1e9,
                        spPr=error_properties,
                    )
                series.marker.symbol = marker_symbol
                if marker_symbol != "none":
                    series.marker.size = 5
                    # Marker-only series otherwise fall back to the workbook
                    # theme color after their connecting line is hidden. Keep
                    # point markers and optional line markers in the selected
                    # LENZ palette.
                    series.marker.graphicalProperties.solidFill = series_color
                    series.marker.graphicalProperties.line.solidFill = series_color

            for chart_index, group in enumerate(chart_groups):
                chart = LineChart()
                chart.x_axis = TextAxis(axId=10, crossAx=100)
                chart.title = group.title
                chart.title.overlay = False
                style_chart_title(chart)
                chart.style = 2
                chart.varyColors = False
                chart.height = excel_options.chart_height
                chart.width = excel_options.chart_width
                chart.graphical_properties = GraphicalProperties()
                chart.graphical_properties.solidFill = "FFFFFF"
                chart.graphical_properties.line.noFill = True
                chart.plot_area.spPr = GraphicalProperties()
                chart.plot_area.spPr.solidFill = "FFFFFF"
                chart.plot_area.spPr.line.noFill = True
                chart.roundedCorners = True
                chart.display_blanks = "gap"
                if excel_options.legend == "None":
                    chart.legend = None
                else:
                    chart.legend.position = excel_legend_positions.get(
                        excel_options.legend,
                        "b",
                    )
                    chart.legend.overlay = False
                    chart.legend.txPr = chart_text_properties(font_size=900)
                chart.y_axis.title = group.primary_unit
                chart.y_axis.title.overlay = False
                chart.y_axis.delete = False
                chart.y_axis.axId = 100
                chart.y_axis.crossAx = chart.x_axis.axId
                chart.y_axis.axPos = "l"
                chart.y_axis.crosses = "min"
                chart.y_axis.tickLblPos = "nextTo"
                chart.y_axis.number_format = engineering_number_format(
                    group.primary_unit
                )
                chart.x_axis.axPos = "b"
                chart.x_axis.delete = False
                chart.x_axis.crosses = "min"
                chart.x_axis.tickLblPos = "low"
                tick_skip = max(1, math.ceil(len(chart_samples) / 7))
                chart.x_axis.tickLblSkip = tick_skip
                chart.x_axis.tickMarkSkip = tick_skip
                chart.x_axis.title = excel_options.x_label
                chart.x_axis.title.overlay = False
                if not excel_options.show_grid:
                    chart.y_axis.majorGridlines = None
                style_chart_axis(chart.x_axis)
                style_chart_axis(chart.y_axis)
                set_axis_bounds(
                    chart.y_axis,
                    group.primary_tags,
                    group.primary_unit,
                    indexed=indexed_layout,
                )
                for tag in group.primary_tags:
                    data_column = sample_tag_indexes[tag.key] + (
                        indexed_first_column
                        if indexed_layout
                        else raw_first_column
                    )
                    values = Reference(
                        chart_data_sheet,
                        min_col=data_column,
                        min_row=1,
                        max_row=chart_last_sheet_row,
                    )
                    chart.add_data(values, titles_from_data=True)
                    style_series(chart.series[-1], tag)
                    cache_series_values(chart.series[-1], tag)
                    set_time_categories(chart.series[-1])
                if group.secondary_tags:
                    secondary = LineChart()
                    secondary.style = 2
                    secondary.varyColors = False
                    secondary.y_axis.axId = 200
                    secondary.y_axis.title = group.secondary_unit
                    secondary.y_axis.title.overlay = False
                    secondary.y_axis.delete = False
                    secondary.y_axis.axPos = "r"
                    secondary.y_axis.crosses = "max"
                    secondary.y_axis.tickLblPos = "high"
                    secondary.y_axis.crossAx = chart.x_axis.axId
                    secondary.y_axis.number_format = engineering_number_format(
                        group.secondary_unit or "Value"
                    )
                    secondary.y_axis.majorGridlines = None
                    style_chart_axis(secondary.y_axis)
                    set_axis_bounds(
                        secondary.y_axis,
                        group.secondary_tags,
                        group.secondary_unit or "Value",
                    )
                    for tag in group.secondary_tags:
                        data_column = sample_tag_indexes[tag.key] + raw_first_column
                        values = Reference(
                            chart_data_sheet,
                            min_col=data_column,
                            min_row=1,
                            max_row=chart_last_sheet_row,
                        )
                        secondary.add_data(values, titles_from_data=True)
                        style_series(secondary.series[-1], tag)
                        cache_series_values(secondary.series[-1], tag)
                        set_time_categories(secondary.series[-1])
                    chart += secondary
                # Leave a visible gutter based on the selected chart height.
                chart_row_step = max(
                    32,
                    math.ceil(excel_options.chart_height * 2.15),
                )
                chart_row = 3 + chart_index * chart_row_step
                plot_sheet.add_chart(chart, f"A{chart_row}")
            workbook.active = workbook.sheetnames.index("Plots")

        workbook.save(temporary_destination)
        temporary_destination.replace(destination)
    except Exception:
        workbook.close()
        temporary_destination.unlink(missing_ok=True)
        raise
    return total_rows
