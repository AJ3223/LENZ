from __future__ import annotations

import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import duckdb
from openpyxl.chart.axis import TextAxis
from openpyxl import load_workbook

from lenz.config import (
    EXCEL_DATA_ROWS_PER_SHEET,
    MAX_CONDITIONS,
    SourceSpec,
)
from lenz.database import HistorianRepository
from lenz.exporter import (
    EXCEL_MAX_CELL_TEXT_LENGTH,
    EXCEL_MAX_COLUMNS,
    export_to_excel,
)
from lenz.formulas import FormulaDefinition, FormulaVariable, PLOT_STYLE_POINTS
from lenz.models import (
    CONDITION_MATCH_ANY,
    Condition,
    QueryRequest,
    QuerySummary,
    TagIdentity,
)
from lenz.plotting import (
    EXCEL_LAYOUT_INDEXED,
    EXCEL_LAYOUT_PAIRED,
    ExcelPlotOptions,
)


def series_value_formula(series) -> str:
    if getattr(series, "yVal", None) is not None:
        return series.yVal.numRef.f
    return series.val.numRef.f


def series_category_formula(series) -> str:
    if getattr(series.cat, "numRef", None) is not None:
        return series.cat.numRef.f
    return series.cat.strRef.f


def chart_title_text(chart) -> str:
    if chart.title is None or chart.title.tx is None:
        return ""
    return "".join(
        run.t or ""
        for paragraph in chart.title.tx.rich.p
        for run in paragraph.r
    )


class QueryEngineTests(unittest.TestCase):
    def setUp(self):
        self.db_path = Path(__file__).parent / "_runtime_test.duckdb"
        self.db_path.unlink(missing_ok=True)
        connection = duckdb.connect(str(self.db_path))
        connection.execute(
            """
            CREATE TABLE ip21_history (
                time_stamp TIMESTAMP, area VARCHAR, tag VARCHAR, server VARCHAR,
                map VARCHAR, value DOUBLE, description VARCHAR, units VARCHAR
            );
            INSERT INTO ip21_history VALUES
              ('2026-07-01 00:00:00', 'A', 'FLOW-A', 'S', 'M', 9000, 'A flow', 'lb/h'),
              ('2026-07-01 00:00:00', 'A', 'FLOW-B', 'S', 'M', 6000, 'B flow', 'lb/h'),
              ('2026-07-01 00:01:00', 'A', 'FLOW-A', 'S', 'M', 9001, 'A flow', 'lb/h'),
              ('2026-07-01 00:01:00', 'A', 'FLOW-B', 'S', 'M', 4000, 'B flow', 'lb/h'),
              ('2026-07-01 00:02:00', 'A', 'FLOW-A', 'S', 'M', 7000, 'A flow', 'lb/h'),
              ('2026-07-01 00:02:00', 'A', 'FLOW-B', 'S', 'M', 6001, 'B flow', 'lb/h');
            """
        )
        connection.close()
        source = SourceSpec(
            key="test", label="Test", path=self.db_path, table="ip21_history",
            timestamp_column="time_stamp", value_column="value",
            has_row_metadata=True, units_column="units",
        )
        self.repository = HistorianRepository(source)
        self.a = TagIdentity("FLOW-A", "S", "M", "A", "A flow", "lb/h")
        self.b = TagIdentity("FLOW-B", "S", "M", "A", "B flow", "degF")

    def tearDown(self):
        self.db_path.unlink(missing_ok=True)
        (Path(__file__).parent / "_runtime_export.xlsx").unlink(missing_ok=True)
        (Path(__file__).parent / "_runtime_combined_export.xlsx").unlink(
            missing_ok=True
        )
        (Path(__file__).parent / "_runtime_many_series.xlsx").unlink(
            missing_ok=True
        )
        (Path(__file__).parent / "_runtime_too_wide.xlsx").unlink(
            missing_ok=True
        )
        (Path(__file__).parent / "_runtime_custom_excel.xlsx").unlink(
            missing_ok=True
        )
        (Path(__file__).parent / "_runtime_indexed_export.xlsx").unlink(
            missing_ok=True
        )
        (Path(__file__).parent / "_runtime_formula_export.xlsx").unlink(
            missing_ok=True
        )
        (Path(__file__).parent / "_runtime_u_value_export.xlsx").unlink(
            missing_ok=True
        )

    def test_all_conditions_apply_at_same_timestamp(self):
        request = QueryRequest(
            selected_tags=(self.a, self.b),
            conditions=(Condition(self.a, ">", 8000), Condition(self.b, ">", 5000)),
            start=datetime(2026, 7, 1), end=datetime(2026, 7, 1, 0, 2),
        )
        summary = self.repository.summarize(request)
        rows = self.repository.preview(request, 100)
        self.assertEqual(summary.result_rows, 2)
        self.assertEqual(summary.matching_timestamps, 1)
        self.assertEqual({row[1] for row in rows}, {"FLOW-A", "FLOW-B"})

    def test_any_condition_accepts_staggered_matches(self):
        connection = duckdb.connect(str(self.db_path))
        connection.execute(
            """
            INSERT INTO ip21_history VALUES
              ('2026-07-01 00:00:00', 'A', 'FLAG-1', 'S',
               'IP_DISCRETEMAP', 1, 'First running flag', ''),
              ('2026-07-01 00:00:00', 'A', 'FLAG-2', 'S',
               'IP_DISCRETEMAP', 0, 'Second running flag', ''),
              ('2026-07-01 00:01:00', 'A', 'FLAG-1', 'S',
               'IP_DISCRETEMAP', 0, 'First running flag', ''),
              ('2026-07-01 00:01:00', 'A', 'FLAG-2', 'S',
               'IP_DISCRETEMAP', 1, 'Second running flag', ''),
              ('2026-07-01 00:02:00', 'A', 'FLAG-1', 'S',
               'IP_DISCRETEMAP', 0, 'First running flag', ''),
              ('2026-07-01 00:02:00', 'A', 'FLAG-2', 'S',
               'IP_DISCRETEMAP', 0, 'Second running flag', '')
            """
        )
        connection.close()
        flag_1 = TagIdentity("FLAG-1", "S", "IP_DISCRETEMAP")
        flag_2 = TagIdentity("FLAG-2", "S", "IP_DISCRETEMAP")
        conditions = (Condition(flag_1, "=", 1), Condition(flag_2, "=", 1))
        all_request = QueryRequest(
            selected_tags=(self.a,),
            conditions=conditions,
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )
        any_request = QueryRequest(
            selected_tags=(self.a,),
            conditions=conditions,
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
            condition_match_mode=CONDITION_MATCH_ANY,
        )

        self.assertEqual(self.repository.summarize(all_request), QuerySummary(0, 0))
        self.assertEqual(self.repository.summarize(any_request), QuerySummary(2, 2))
        self.assertEqual(
            [row[0].minute for row in self.repository.preview(any_request, 100)],
            [0, 1],
        )
        self.assertEqual(
            self.repository.condition_matching_ranges(any_request),
            ((datetime(2026, 7, 1), datetime(2026, 7, 1, 0, 1)),),
        )

    def test_any_condition_uses_or_between_rules_on_the_same_tag(self):
        request = QueryRequest(
            selected_tags=(self.a,),
            conditions=(Condition(self.b, "<", 5000), Condition(self.b, ">", 6000)),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
            condition_match_mode=CONDITION_MATCH_ANY,
        )

        rows = self.repository.preview(request, 100)

        self.assertEqual([row[0].minute for row in rows], [1, 2])

    def test_any_condition_works_with_interval_materialization(self):
        request = QueryRequest(
            selected_tags=(self.a, self.b),
            conditions=(Condition(self.a, ">", 8000), Condition(self.b, ">", 5000)),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
            sample_seconds=120,
            condition_match_mode=CONDITION_MATCH_ANY,
        )

        self.assertEqual(self.repository.summarize(request), QuerySummary(4, 2))
        self.assertEqual(
            self.repository.condition_matching_ranges(request),
            ((datetime(2026, 7, 1), datetime(2026, 7, 1, 0, 2)),),
        )

    def test_no_conditions_returns_all_selected_rows(self):
        request = QueryRequest(
            selected_tags=(self.a,), conditions=(),
            start=datetime(2026, 7, 1), end=datetime(2026, 7, 1, 0, 2),
        )
        self.assertEqual(self.repository.summarize(request).result_rows, 3)
        self.assertEqual(self.repository.condition_matching_ranges(request), ())

    def test_unsupported_condition_match_mode_is_rejected(self):
        request = QueryRequest(
            selected_tags=(self.a,),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
            condition_match_mode="sometimes",
        )

        with self.assertRaisesRegex(ValueError, "all.*any"):
            self.repository.summarize(request)

    def test_requested_interval_aggregates_preview_and_export_rows(self):
        request = QueryRequest(
            selected_tags=(self.a,),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
            sample_seconds=90,
        )

        summary = self.repository.summarize(request)
        rows = self.repository.preview(request, 100)

        self.assertEqual(summary, QuerySummary(2, 2))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], datetime(2026, 7, 1))
        self.assertAlmostEqual(rows[0][2], (9000 + 9001) / 2)
        self.assertEqual(rows[1][0], datetime(2026, 7, 1, 0, 1, 30))
        self.assertAlmostEqual(rows[1][2], 7000)

        destination = Path(__file__).parent / "_runtime_interval_export.xlsx"
        export_to_excel(
            self.repository,
            request,
            summary,
            destination,
            plot_tags=(self.a,),
        )
        workbook = load_workbook(destination, read_only=False, data_only=True)
        try:
            self.assertEqual(workbook["Query Details"]["B17"].value, "90 seconds")
            self.assertEqual(
                sum(1 for _row in workbook["Wide Data"].iter_rows()),
                3,
            )
        finally:
            workbook.close()
            destination.unlink(missing_ok=True)

    def test_preloaded_superset_reuses_one_live_historian_read(self):
        source = SourceSpec(
            key="live-test",
            label="Live test",
            path=None,
            table="live_history",
            timestamp_column="time_stamp",
            value_column="value",
            has_row_metadata=True,
            units_column="units",
            kind="live-ip21",
        )
        repository = HistorianRepository(source)
        start = datetime(2026, 7, 1)
        end = datetime(2026, 7, 1, 0, 5)
        superset = QueryRequest(
            selected_tags=(self.a, self.b),
            conditions=(),
            start=start,
            end=end,
            sample_seconds=300,
        )
        subset = QueryRequest(
            selected_tags=(self.a,),
            conditions=(),
            start=start,
            end=end,
            sample_seconds=300,
        )
        rows = [
            (start, "FLOW-A", 10.0, "lb/h", "A", "A flow", "S", "M", start),
            (start, "FLOW-B", 20.0, "degF", "A", "B flow", "S", "M", start),
        ]
        try:
            with patch(
                "lenz.live_ip21.iter_history",
                return_value=iter(rows),
            ) as history:
                repository.preload(superset)
                summary = repository.summarize(subset)
                preview = repository.preview(subset, 10)

            history.assert_called_once_with(
                list(superset.selected_tags),
                start,
                end,
                sample_seconds=300,
            )
            self.assertEqual(summary, QuerySummary(1, 1))
            self.assertEqual([row[1] for row in preview], ["FLOW-A"])
        finally:
            repository.close()

    def test_condition_matching_ranges_follow_actual_matching_minutes(self):
        request = QueryRequest(
            selected_tags=(self.a,),
            conditions=(Condition(self.b, ">", 5000),),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )

        self.assertEqual(
            self.repository.condition_matching_ranges(request),
            (
                (datetime(2026, 7, 1), datetime(2026, 7, 1)),
                (datetime(2026, 7, 1, 0, 2), datetime(2026, 7, 1, 0, 2)),
            ),
        )

    def test_chart_sample_spans_full_query_after_table_preview_is_truncated(self):
        connection = duckdb.connect(str(self.db_path))
        connection.execute(
            """
            INSERT INTO ip21_history
            SELECT TIMESTAMP '2026-07-02 00:00:00'
                       + minute_number * INTERVAL '1 minute',
                   'A', 'LONG-RANGE', 'S', 'M',
                   CASE WHEN minute_number = 7 THEN 999 ELSE minute_number END,
                   'Long range', 'psi'
            FROM range(20) AS generated(minute_number)
            """
        )
        connection.close()
        identity = TagIdentity(
            "LONG-RANGE", "S", "M", "A", "Long range", "psi"
        )
        request = QueryRequest(
            selected_tags=(identity,),
            conditions=(),
            start=datetime(2026, 7, 2),
            end=datetime(2026, 7, 2, 0, 19),
        )

        preview = self.repository.preview(request, 5)
        with (
            patch("lenz.database.MAX_CHART_PREVIEW_POINTS", 5),
            patch("lenz.database.MAX_CHART_POINTS_PER_SERIES", 5),
            patch("lenz.database.MIN_CHART_POINTS_PER_SERIES", 2),
        ):
            chart_rows = self.repository.chart_rows(request)

        self.assertEqual(preview[-1][0], datetime(2026, 7, 2, 0, 4))
        self.assertEqual(chart_rows[0][0], request.start)
        self.assertEqual(chart_rows[-1][0], request.end)
        self.assertLessEqual(len(chart_rows), 6)
        self.assertIn(999.0, [row[2] for row in chart_rows])

    def test_snapshot_catalog_uses_the_same_numeric_map_contract_as_live(self):
        connection = duckdb.connect(str(self.db_path))
        connection.execute(
            """
            INSERT INTO ip21_history VALUES
              ('2026-07-01 00:00:00', 'A', 'STATUS', 'S',
               'IP_TEXTMAP', NULL, 'Unit status', '')
            """
        )
        connection.close()

        status = next(tag for tag in self.repository.list_tags() if tag.tag == "STATUS")

        self.assertFalse(status.numeric)

    def test_conditions_on_one_identity_must_match_the_same_observation(self):
        connection = duckdb.connect(str(self.db_path))
        connection.execute(
            """
            INSERT INTO ip21_history VALUES
              ('2026-07-01 00:03:00', 'A', 'FLOW-A', 'S', 'M', 123, 'A flow', 'lb/h'),
              ('2026-07-01 00:03:00', 'A', 'FLOW-B', 'S', 'M', 1, 'B flow', 'degF'),
              ('2026-07-01 00:03:00', 'A', 'FLOW-B', 'S', 'M', 10, 'B flow', 'degF')
            """
        )
        connection.close()
        request = QueryRequest(
            selected_tags=(self.a,),
            conditions=(
                Condition(self.b, "<", 2),
                Condition(self.b, ">", 9),
            ),
            start=datetime(2026, 7, 1, 0, 3),
            end=datetime(2026, 7, 1, 0, 3),
        )

        self.assertEqual(self.repository.summarize(request).result_rows, 0)
        self.assertEqual(self.repository.preview(request, 100), [])

    def test_excel_export_contains_long_wide_identity_and_condition_sheets(self):
        request = QueryRequest(
            selected_tags=(self.a, self.b),
            conditions=(Condition(self.b, ">", 5000),),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
            condition_match_mode=CONDITION_MATCH_ANY,
        )
        summary = self.repository.summarize(request)
        destination = Path(__file__).parent / "_runtime_export.xlsx"
        export_to_excel(
            self.repository,
            request,
            summary,
            destination,
            plot_tags=(self.a, self.b),
        )
        workbook = load_workbook(destination, read_only=False, data_only=False)
        try:
            self.assertEqual(
                workbook.sheetnames,
                [
                    "Query Details",
                    "Tag Dictionary",
                    "Conditions",
                    "Wide Data",
                    "Chart Data",
                    "Plots",
                ],
            )
            self.assertNotIn("Raw Data", workbook.sheetnames)
            self.assertEqual(workbook["Chart Data"].sheet_state, "hidden")
            self.assertEqual(
                sum(1 for _row in workbook["Wide Data"].iter_rows()), 3
            )
            self.assertIn("FLOW-A [S | M]", workbook["Wide Data"]["B1"].value)
            self.assertEqual(workbook["Conditions"]["A2"].value, "FLOW-B")
            self.assertIn("At least one", workbook["Conditions"]["F2"].value)
            self.assertEqual(
                workbook["Query Details"]["B18"].value,
                "Any condition (OR)",
            )
            charts = workbook["Plots"]._charts
            self.assertEqual(len(charts), 2)
            self.assertEqual([len(chart.series) for chart in charts], [1, 1])
            self.assertTrue(all(chart.varyColors is False for chart in charts))
            self.assertTrue(
                all(
                    chart.x_axis.delete is False
                    and chart.y_axis.delete is False
                    for chart in charts
                )
            )
            self.assertEqual(
                charts[0].series[0].tx.strRef.f,
                "'Chart Data'!D1",
            )
            self.assertEqual(workbook["Chart Data"]["D1"].value, "FLOW-A")
            self.assertIn(
                "'Chart Data'!$D$2:$D$3",
                series_value_formula(charts[0].series[0]),
            )
            self.assertIn(
                "'Chart Data'!$E$2:$E$3",
                series_value_formula(charts[1].series[0]),
            )
            self.assertEqual(
                workbook["Chart Data"]["D2"].value,
                "=IF(ISNUMBER('Wide Data'!$B$2),'Wide Data'!$B$2,NA())",
            )
        finally:
            workbook.close()

    def test_excel_export_can_combine_different_units_on_one_chart(self):
        request = QueryRequest(
            selected_tags=(self.a, self.b),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )
        summary = self.repository.summarize(request)
        destination = Path(__file__).parent / "_runtime_combined_export.xlsx"

        export_to_excel(
            self.repository,
            request,
            summary,
            destination,
            plot_tags=(self.a, self.b),
            plot_chart_mode="combined",
        )

        with ZipFile(destination) as archive:
            chart_xml = archive.read("xl/charts/chart1.xml").decode("utf-8")
        self.assertIn("<catAx", chart_xml)
        self.assertNotIn("<dateAx", chart_xml)

        workbook = load_workbook(destination, read_only=False, data_only=False)
        try:
            self.assertEqual(workbook.active.title, "Plots")
            self.assertEqual(workbook["Plots"].sheet_view.zoomScale, 75)
            charts = workbook["Plots"]._charts
            self.assertEqual(len(charts), 1)
            component_charts = charts[0]._charts
            self.assertEqual(len(component_charts), 2)
            self.assertEqual(
                [len(chart.series) for chart in component_charts],
                [1, 1],
            )
            self.assertNotEqual(
                component_charts[0].y_axis.axId,
                component_charts[1].y_axis.axId,
            )
            self.assertEqual(component_charts[0].y_axis.axPos, "l")
            self.assertEqual(component_charts[1].y_axis.axPos, "r")
            self.assertEqual(component_charts[1].y_axis.crosses, "max")
            self.assertIsInstance(component_charts[0].x_axis, TextAxis)
            self.assertEqual(component_charts[0].x_axis.tickLblSkip, 1)
            self.assertIsNone(charts[0].layout)
            self.assertFalse(charts[0].title.overlay)
            self.assertFalse(component_charts[0].x_axis.title.overlay)
            self.assertFalse(component_charts[0].y_axis.title.overlay)
            self.assertFalse(component_charts[1].y_axis.title.overlay)
            self.assertEqual(charts[0].legend.position, "b")
            self.assertEqual(charts[0].anchor.ext.cx, 8_280_000)
            self.assertEqual(charts[0].anchor.ext.cy, 4_500_000)
            self.assertTrue(
                all(
                    component.varyColors is False
                    for component in component_charts
                )
            )
            self.assertTrue(
                all(
                    component.y_axis.delete is False
                    for component in component_charts
                )
            )
            self.assertFalse(component_charts[0].x_axis.delete)
            self.assertEqual(
                workbook["Query Details"]["B9"].value,
                "Paired primary and secondary unit axes",
            )
            formulas = [
                series_value_formula(series)
                for chart in component_charts
                for series in chart.series
            ]
            category_formulas = [
                series_category_formula(series)
                for chart in component_charts
                for series in chart.series
            ]
            self.assertIn("'Chart Data'!$D$2:$D$4", formulas[0])
            self.assertIn("'Chart Data'!$E$2:$E$4", formulas[1])
            self.assertEqual(
                category_formulas,
                [
                    "'Chart Data'!$B$2:$B$4",
                    "'Chart Data'!$B$2:$B$4",
                ],
            )
        finally:
            workbook.close()

    def test_excel_export_includes_calculated_series_and_formula_metadata(self):
        request = QueryRequest(
            selected_tags=(self.a, self.b),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )
        formula = FormulaDefinition(
            "ratio01",
            "Flow ratio",
            "a / b",
            "ratio",
            (
                FormulaVariable("a", self.a),
                FormulaVariable("b", self.b),
            ),
            PLOT_STYLE_POINTS,
        )
        destination = Path(__file__).parent / "_runtime_formula_export.xlsx"
        export_to_excel(
            self.repository,
            request,
            self.repository.summarize(request),
            destination,
            plot_tags=(self.a, formula.identity),
            formula_definitions=(formula,),
            series_styles={formula.identity.key: PLOT_STYLE_POINTS},
        )
        workbook = load_workbook(destination, read_only=False, data_only=False)
        try:
            self.assertIn("Formulas", workbook.sheetnames)
            self.assertEqual(workbook["Formulas"]["B2"].value, "a / b")
            self.assertIn("Flow ratio", workbook["Wide Data"]["D1"].value)
            self.assertAlmostEqual(workbook["Wide Data"]["D2"].value, 1.5)
            formula_series = workbook["Plots"]._charts[1].series[0]
            self.assertTrue(formula_series.graphicalProperties.line.noFill)
            self.assertEqual(formula_series.marker.symbol, "circle")
            self.assertEqual(
                formula_series.marker.graphicalProperties.solidFill.srgbClr,
                "FF7F0E",
            )
            self.assertEqual(
                formula_series.marker.graphicalProperties.line.solidFill.srgbClr,
                "FF7F0E",
            )
        finally:
            workbook.close()

    def test_excel_export_escapes_every_formula_metadata_prefix(self):
        request = QueryRequest(
            selected_tags=(),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )
        formulas = tuple(
            FormulaDefinition(
                f"safe{index}",
                f"{prefix}Calculated",
                f"{prefix}a",
                f"{prefix}unit",
                (FormulaVariable("a", self.a),),
            )
            for index, prefix in enumerate(("=", "+", "-", "@"))
        )
        destination = Path(__file__).parent / "_runtime_formula_export.xlsx"

        export_to_excel(
            self.repository,
            request,
            QuerySummary(result_rows=0, matching_timestamps=0),
            destination,
            formula_definitions=formulas,
        )

        workbook = load_workbook(destination, read_only=False, data_only=False)
        try:
            metadata_rows = list(
                workbook["Formulas"].iter_rows(
                    min_row=2,
                    max_row=5,
                    min_col=1,
                    max_col=3,
                    values_only=True,
                )
            )
            self.assertEqual(
                metadata_rows,
                [
                    ("'=Calculated", "'=a", "'=unit"),
                    ("'+Calculated", "'+a", "'+unit"),
                    ("'-Calculated", "'-a", "'-unit"),
                    ("'@Calculated", "'@a", "'@unit"),
                ],
            )
        finally:
            workbook.close()

    def test_excel_export_supports_a_configured_u_value_without_source_tags(self):
        u_value = TagIdentity(
            "HX-1 U",
            "LENZ",
            "U_VALUE",
            "HX-1",
            "Configured heat-exchanger U-value",
            "Btu/hr-ft²-°F",
            source_kind="u_value",
            import_id="HX-1",
        )
        request = QueryRequest(
            selected_tags=(),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )
        additional_rows = (
            (
                datetime(2026, 7, 1),
                u_value.tag,
                69.5,
                u_value.units,
                u_value.area,
                u_value.description,
                u_value.server,
                u_value.map_name,
                datetime(2026, 7, 1),
            ),
            (
                datetime(2026, 7, 1, 0, 2),
                u_value.tag,
                71.25,
                u_value.units,
                u_value.area,
                u_value.description,
                u_value.server,
                u_value.map_name,
                datetime(2026, 7, 1, 0, 2),
            ),
        )
        destination = Path(__file__).parent / "_runtime_u_value_export.xlsx"

        exported = export_to_excel(
            self.repository,
            request,
            QuerySummary(result_rows=0, matching_timestamps=0),
            destination,
            plot_tags=(u_value,),
            additional_tags=(u_value,),
            additional_rows=additional_rows,
        )

        self.assertEqual(exported, 2)
        workbook = load_workbook(destination, read_only=False, data_only=False)
        try:
            self.assertIn("HX-1 U", workbook["Wide Data"]["B1"].value)
            self.assertEqual(workbook["Wide Data"]["B2"].value, 69.5)
            self.assertEqual(workbook["Wide Data"]["B3"].value, 71.25)
            self.assertEqual(len(workbook["Plots"]._charts), 1)
            self.assertEqual(len(workbook["Plots"]._charts[0].series), 1)
        finally:
            workbook.close()

    def test_excel_vertical_style_uses_full_height_error_bars(self):
        request = QueryRequest(
            selected_tags=(self.a,),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )
        destination = Path(__file__).parent / "_runtime_formula_export.xlsx"
        export_to_excel(
            self.repository,
            request,
            self.repository.summarize(request),
            destination,
            plot_tags=(self.a,),
            series_styles={self.a.key: "vertical"},
        )
        workbook = load_workbook(destination, read_only=False, data_only=False)
        try:
            series = workbook["Plots"]._charts[0].series[0]
            self.assertIsNotNone(series.errBars)
            self.assertEqual(series.errBars.errDir, "y")
            self.assertEqual(series.errBars.val, 1e9)
            self.assertTrue(series.errBars.noEndCap)
        finally:
            workbook.close()

    def test_excel_sparse_vertical_style_uses_na_for_missing_values(self):
        quality = TagIdentity(
            "Quality: MOIST_KF /% water",
            "Imported Quality",
            "QUALITY_TEST",
            "",
            "Sparse quality result",
            "%",
            source_kind="imported",
            import_id="quality-test",
        )
        request = QueryRequest(
            selected_tags=(self.a,),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )
        additional_rows = (
            (
                datetime(2026, 7, 1, 0, 1),
                quality.tag,
                0.05,
                quality.units,
                quality.area,
                quality.description,
                quality.server,
                quality.map_name,
                datetime(2026, 7, 1, 0, 1),
            ),
            (
                datetime(2026, 7, 1, 0, 2),
                quality.tag,
                0.0,
                quality.units,
                quality.area,
                quality.description,
                quality.server,
                quality.map_name,
                datetime(2026, 7, 1, 0, 2),
            ),
        )
        destination = Path(__file__).parent / "_runtime_formula_export.xlsx"

        export_to_excel(
            self.repository,
            request,
            self.repository.summarize(request),
            destination,
            plot_tags=(self.a, quality),
            additional_tags=(quality,),
            additional_rows=additional_rows,
            series_styles={quality.key: "vertical"},
        )

        workbook = load_workbook(destination, read_only=False, data_only=False)
        try:
            chart_data = workbook["Chart Data"]
            self.assertIsNone(workbook["Wide Data"]["C2"].value)
            self.assertEqual(workbook["Wide Data"]["C4"].value, 0.0)
            self.assertEqual(
                [chart_data[f"E{row}"].value for row in range(2, 5)],
                [
                    "=IF(ISNUMBER('Wide Data'!$C$2),'Wide Data'!$C$2,NA())",
                    "=IF(ISNUMBER('Wide Data'!$C$3),'Wide Data'!$C$3,NA())",
                    "=IF(ISNUMBER('Wide Data'!$C$4),'Wide Data'!$C$4,NA())",
                ],
            )
            event_series = workbook["Plots"]._charts[0].series[-1]
            self.assertIsNotNone(event_series.errBars)
            cached_points = event_series.val.numRef.numCache.pt
            self.assertEqual([point.idx for point in cached_points], [1, 2])
            self.assertEqual([point.v for point in cached_points], [0.05, 0.0])
        finally:
            workbook.close()

    def test_excel_event_series_overlays_multiple_regular_variables(self):
        request = QueryRequest(
            selected_tags=(self.a, self.b),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )
        event = FormulaDefinition(
            "event01",
            "Event",
            "a / b",
            "event",
            (
                FormulaVariable("a", self.a),
                FormulaVariable("b", self.b),
            ),
            "vertical",
        )
        destination = Path(__file__).parent / "_runtime_formula_export.xlsx"
        export_to_excel(
            self.repository,
            request,
            self.repository.summarize(request),
            destination,
            plot_tags=(self.a, self.b, event.identity),
            excel_options=ExcelPlotOptions(layout=EXCEL_LAYOUT_PAIRED),
            formula_definitions=(event,),
            series_styles={event.identity.key: "vertical"},
        )
        workbook = load_workbook(destination, read_only=False, data_only=False)
        try:
            charts = workbook["Plots"]._charts
            self.assertEqual(len(charts), 1)
            components = charts[0]._charts
            self.assertEqual([len(item.series) for item in components], [2, 1])
            self.assertIsNotNone(components[0].series[1].errBars)
            self.assertEqual(components[0].y_axis.title.tx.rich.p[0].r[0].t, "lb/h")
            self.assertEqual(components[1].y_axis.title.tx.rich.p[0].r[0].t, "degF")
        finally:
            workbook.close()

    def test_excel_indexed_overlay_puts_unlike_units_on_one_auditable_scale(self):
        request = QueryRequest(
            selected_tags=(self.a, self.b),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )
        summary = self.repository.summarize(request)
        destination = Path(__file__).parent / "_runtime_indexed_export.xlsx"

        export_to_excel(
            self.repository,
            request,
            summary,
            destination,
            plot_tags=(self.a, self.b),
            excel_options=ExcelPlotOptions(layout=EXCEL_LAYOUT_INDEXED),
        )

        workbook = load_workbook(destination, read_only=False, data_only=False)
        try:
            charts = workbook["Plots"]._charts
            self.assertEqual(len(charts), 1)
            self.assertEqual(len(charts[0].series), 2)
            formulas = [
                series_value_formula(series)
                for series in charts[0].series
            ]
            self.assertEqual(
                formulas,
                [
                    "'Chart Data'!$F$2:$F$4",
                    "'Chart Data'!$G$2:$G$4",
                ],
            )
            self.assertEqual(
                workbook["Chart Data"]["F2"].value,
                "=IFERROR(D2/D$2*100,NA())",
            )
            self.assertEqual(
                workbook["Query Details"]["B9"].value,
                "Indexed overlay (first visible value = 100)",
            )
        finally:
            workbook.close()

    def test_excel_plot_configuration_is_applied_independently(self):
        request = QueryRequest(
            selected_tags=(self.a, self.b),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )
        summary = self.repository.summarize(request)
        destination = Path(__file__).parent / "_runtime_custom_excel.xlsx"
        options = ExcelPlotOptions(
            layout=EXCEL_LAYOUT_PAIRED,
            x_start=0.5,
            x_end=1.0,
            title_prefix="Custom workbook",
            x_label="Sample time",
            line_width=2.5,
            legend="Right",
            show_grid=False,
            chart_width=20,
            chart_height=10,
            marker="Circle",
            palette="Colorblind",
            vary_line_styles=True,
            point_budget=500,
        )

        export_to_excel(
            self.repository,
            request,
            summary,
            destination,
            plot_tags=(self.a, self.b),
            excel_options=options,
        )

        workbook = load_workbook(destination, read_only=False, data_only=False)
        try:
            chart = workbook["Plots"]._charts[0]
            components = chart._charts
            self.assertIn("Custom workbook", chart_title_text(chart))
            self.assertEqual(chart.legend.position, "r")
            self.assertEqual(chart.anchor.ext.cx, 7_200_000)
            self.assertEqual(chart.anchor.ext.cy, 3_600_000)
            self.assertIsNone(components[0].y_axis.majorGridlines)
            formulas = [
                series_value_formula(series)
                for component in components
                for series in component.series
            ]
            self.assertEqual(
                formulas,
                [
                    "'Chart Data'!$D$2:$D$3",
                    "'Chart Data'!$E$2:$E$3",
                ],
            )
            self.assertEqual(
                workbook["Chart Data"]["D2"].value,
                "=IF(ISNUMBER('Wide Data'!$B$3),'Wide Data'!$B$3,NA())",
            )
            self.assertTrue(
                all(
                    series.graphicalProperties.line.width == 31_750
                    for component in components
                    for series in component.series
                )
            )
            styled_series = [
                series
                for component in components
                for series in component.series
            ]
            self.assertTrue(
                all(series.marker.symbol == "circle" for series in styled_series)
            )
            self.assertEqual(
                styled_series[1].graphicalProperties.line.prstDash,
                "dash",
            )
            self.assertEqual(
                workbook["Query Details"]["B11"].value,
                500,
            )
            self.assertIn(
                "Colorblind palette",
                workbook["Query Details"]["B12"].value,
            )
        finally:
            workbook.close()

    def test_combined_excel_export_keeps_every_series_above_chunk_limit(self):
        tags = tuple(
            TagIdentity(f"SERIES-{index:02d}", "S", "M", units="unit")
            for index in range(13)
        )
        connection = duckdb.connect(str(self.db_path))
        connection.executemany(
            """
            INSERT INTO ip21_history
            VALUES ('2026-07-01 00:00:00', 'A', ?, 'S', 'M', ?, '', 'unit')
            """,
            [(tag.tag, index) for index, tag in enumerate(tags)],
        )
        connection.close()
        request = QueryRequest(
            selected_tags=tags,
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1),
        )
        summary = self.repository.summarize(request)
        destination = Path(__file__).parent / "_runtime_many_series.xlsx"

        export_to_excel(
            self.repository,
            request,
            summary,
            destination,
            plot_tags=tags,
            plot_chart_mode="combined",
        )

        workbook = load_workbook(destination, read_only=False, data_only=False)
        try:
            charts = workbook["Plots"]._charts
            self.assertEqual(len(charts), 2)
            self.assertEqual([len(chart.series) for chart in charts], [12, 1])
            self.assertGreaterEqual(
                charts[1].anchor._from.row - charts[0].anchor._from.row,
                32,
            )
            formulas = [
                series_value_formula(series)
                for chart in charts
                for series in chart.series
            ]
            self.assertEqual(len(formulas), 13)
        finally:
            workbook.close()

    def test_excel_export_rejects_more_timestamps_than_one_wide_sheet(self):
        request = QueryRequest(
            selected_tags=(self.a,),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1),
        )
        summary = QuerySummary(
            result_rows=EXCEL_DATA_ROWS_PER_SHEET + 1,
            matching_timestamps=EXCEL_DATA_ROWS_PER_SHEET + 1,
        )
        destination = Path(__file__).parent / "_runtime_too_wide.xlsx"

        with self.assertRaisesRegex(ValueError, "Wide Data"):
            export_to_excel(
                self.repository,
                request,
                summary,
                destination,
            )
        self.assertFalse(destination.exists())

    def test_excel_export_counts_overlapping_additional_boundary_as_one_timestamp(self):
        u_value = TagIdentity(
            "HX-1 U",
            "LENZ",
            "U_VALUE",
            units="Btu/hr-ft2-F",
            source_kind="u_value",
            import_id="HX-1",
        )
        request = QueryRequest(
            selected_tags=(self.a,),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )
        additional_rows = (
            (
                request.end,
                u_value.tag,
                71.25,
                u_value.units,
                u_value.area,
                u_value.description,
                u_value.server,
                u_value.map_name,
                request.end,
            ),
        )
        destination = Path(__file__).parent / "_runtime_too_wide.xlsx"

        with patch("lenz.exporter.EXCEL_DATA_ROWS_PER_SHEET", 3):
            exported = export_to_excel(
                self.repository,
                request,
                self.repository.summarize(request),
                destination,
                additional_tags=(u_value,),
                additional_rows=additional_rows,
            )

        self.assertEqual(exported, 4)
        workbook = load_workbook(destination, read_only=False, data_only=False)
        try:
            self.assertEqual(workbook["Query Details"]["B7"].value, 3)
            self.assertEqual(workbook["Wide Data"].max_row, 4)
            self.assertEqual(workbook["Wide Data"]["C4"].value, 71.25)
        finally:
            workbook.close()

    def test_excel_export_rejects_overlong_cell_text_without_output(self):
        overlong = TagIdentity(
            "LONG-TEXT",
            "LOCAL",
            "MANUAL",
            description="x" * (EXCEL_MAX_CELL_TEXT_LENGTH + 1),
            numeric=False,
        )
        request = QueryRequest(
            selected_tags=(),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1),
        )
        destination = Path(__file__).parent / "_runtime_too_wide.xlsx"

        with self.assertRaisesRegex(ValueError, "32,767"):
            export_to_excel(
                self.repository,
                request,
                QuerySummary(result_rows=0, matching_timestamps=0),
                destination,
                additional_tags=(overlong,),
            )

        self.assertFalse(destination.exists())

    def test_excel_export_rejects_more_than_excel_column_limit(self):
        additional_tags = tuple(
            TagIdentity(f"TAG-{index}", "LOCAL", "MANUAL")
            for index in range(EXCEL_MAX_COLUMNS)
        )
        request = QueryRequest(
            selected_tags=(),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1),
        )
        destination = Path(__file__).parent / "_runtime_too_wide.xlsx"

        with self.assertRaisesRegex(ValueError, "16,384"):
            export_to_excel(
                self.repository,
                request,
                QuerySummary(result_rows=0, matching_timestamps=0),
                destination,
                additional_tags=additional_tags,
            )

        self.assertFalse(destination.exists())

    def test_identity_values_are_parameterized(self):
        odd = TagIdentity("x' OR 1=1 --", "S", "M")
        request = QueryRequest(
            selected_tags=(odd,), conditions=(),
            start=datetime(2026, 7, 1), end=datetime(2026, 7, 1, 0, 2),
        )
        sql, params = self.repository.build_query(request)
        self.assertNotIn(odd.tag, sql)
        self.assertIn(odd.tag, params)
        self.assertEqual(self.repository.preview(request, 10), [])

    def test_documented_condition_limit_executes(self):
        conditions = tuple(Condition(self.a, ">", 0) for _ in range(MAX_CONDITIONS))
        request = QueryRequest(
            selected_tags=(self.a,), conditions=conditions,
            start=datetime(2026, 7, 1), end=datetime(2026, 7, 1, 0, 2),
        )
        self.assertEqual(self.repository.summarize(request).result_rows, 3)

    def test_non_finite_condition_is_rejected(self):
        request = QueryRequest(
            selected_tags=(self.a,),
            conditions=(Condition(self.a, ">", float("nan")),),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )

        with self.assertRaisesRegex(ValueError, "finite"):
            self.repository.summarize(request)

    def test_text_condition_is_rejected(self):
        text_tag = TagIdentity(
            "STATUS",
            "S",
            "IP_TEXTMAP",
            numeric=False,
        )
        request = QueryRequest(
            selected_tags=(self.a,),
            conditions=(Condition(text_tag, "=", 1),),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 1, 0, 2),
        )

        with self.assertRaisesRegex(ValueError, "numeric"):
            self.repository.summarize(request)


if __name__ == "__main__":
    unittest.main()
