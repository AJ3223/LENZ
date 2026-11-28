from __future__ import annotations

from contextlib import contextmanager
import tkinter as tk
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from matplotlib.dates import date2num
from openpyxl import load_workbook

from lenz.formulas import FormulaDefinition, FormulaVariable
from lenz.models import Condition, QueryRequest, QuerySummary, TagIdentity
from lenz.tag_analysis.analysis import (
    PreprocessCondition,
    calculate_metrics,
    filter_rows_by_preprocess_conditions,
    minmax_downsample,
    numeric_series,
    rolling_average,
    slider_position_to_time,
    split_discontinuous_points,
    time_to_slider_position,
)
from lenz.tag_analysis.app import TagAnalysisApp
from lenz.tag_analysis.analysis import AnalysisMarker
from lenz.tag_analysis.config import (
    SeriesVisibility,
    TagAnalysisConfig,
)
from lenz.ui_layout import NO_SAVED_CONFIG_LABEL


def _cancel_callbacks(app) -> None:
    for after_id in app.tk.splitlist(app.tk.call("after", "info")):
        try:
            _script, callback_kind = app.tk.call(
                "after",
                "info",
                after_id,
            )
            if callback_kind == "timer":
                app.after_cancel(after_id)
        except Exception:
            continue


def row(
    timestamp: datetime,
    identity: TagIdentity,
    value: float,
) -> tuple[object, ...]:
    return (
        timestamp,
        identity.tag,
        value,
        identity.units,
        identity.area,
        identity.description,
        identity.server,
        identity.map_name,
        timestamp,
    )


class TagAnalysisMetricTests(unittest.TestCase):
    def setUp(self) -> None:
        self.identity = TagIdentity(
            "TEMP-1",
            "TestHistorian",
            "IP_ANALOGMAP",
            units="degF",
        )
        self.start = datetime(2026, 7, 1)
        self.rows = tuple(
            row(
                self.start + timedelta(hours=index),
                self.identity,
                value,
            )
            for index, value in enumerate((10, 12, 14, 20, 22, 24))
        )

    def test_math_buttons_show_compact_counts(self) -> None:
        formula_button = MagicMock()
        u_value_button = MagicMock()
        app = SimpleNamespace(
            formulas=[object(), object()],
            u_value_equipment_ids=["HX-1"],
            formula_button=formula_button,
            u_value_button=u_value_button,
        )

        TagAnalysisApp._refresh_formula_count(app)
        TagAnalysisApp._refresh_u_value_count(app)

        formula_button.configure.assert_called_once_with(
            text="Calculated tags… (2)"
        )
        u_value_button.configure.assert_called_once_with(
            text="Configured U-values… (1)"
        )

    def test_saved_configuration_defaults_to_protected_none(self) -> None:
        saved_path = Path("pre-flash-heater.json")
        with (
            patch(
                "lenz.tag_analysis.app.list_tag_analysis_configs",
                return_value={"pre-flash heater": saved_path},
            ),
            patch("lenz.tag_analysis.app.threading.Thread"),
        ):
            app = TagAnalysisApp()
            app.withdraw()
            _cancel_callbacks(app)
        try:
            self.assertEqual(
                app.saved_config_combo.cget("values"),
                (NO_SAVED_CONFIG_LABEL, "pre-flash heater"),
            )
            self.assertEqual(
                app.saved_config_var.get(),
                NO_SAVED_CONFIG_LABEL,
            )
            self.assertEqual(str(app.saved_config_combo.cget("state")), "readonly")
            self.assertTrue(
                app.condition_tree.bind("<Double-Button-1>")
            )
            for button in (
                app.load_config_button,
                app.update_config_button,
                app.delete_config_button,
            ):
                self.assertEqual(str(button.cget("state")), "disabled")

            app.saved_config_var.set("pre-flash heater")
            app._saved_config_selection_changed()
            self.assertEqual(
                app._selected_config_path(),
                saved_path,
            )
            self.assertEqual(
                str(app.delete_config_button.cget("state")),
                "normal",
            )

            app.active_config_path = saved_path
            app.saved_config_var.set(NO_SAVED_CONFIG_LABEL)
            app._saved_config_selection_changed()
            self.assertIsNone(app.active_config_path)
            self.assertIsNone(app._selected_config_path())
            self.assertEqual(
                str(app.delete_config_button.cget("state")),
                "disabled",
            )

            with (
                patch(
                    "lenz.tag_analysis.app.simpledialog.askstring",
                    return_value=NO_SAVED_CONFIG_LABEL,
                ),
                patch(
                    "lenz.tag_analysis.app.messagebox.showerror"
                ) as showerror,
                patch(
                    "lenz.tag_analysis.app.save_tag_analysis_config"
                ) as save_config,
            ):
                app._save_config_as()
            save_config.assert_not_called()
            self.assertIn(
                "reserved",
                str(showerror.call_args.args[1]).casefold(),
            )
        finally:
            app.update_idletasks()
            _cancel_callbacks(app)
            app.destroy()

    def test_metrics_recalculate_before_and_after_reference(self) -> None:
        metric = calculate_metrics(
            self.rows,
            (self.identity,),
            self.start,
            self.start + timedelta(hours=5),
            reference_time=self.start + timedelta(hours=3),
        )[0]

        self.assertEqual(metric.samples, 6)
        self.assertEqual(metric.median, 17)
        self.assertEqual(metric.before_median, 12)
        self.assertEqual(metric.after_median, 22)
        self.assertEqual(metric.median_shift, 10)
        self.assertAlmostEqual(metric.median_shift_percent, 1000 / 12)
        self.assertEqual(metric.endpoint_value, 24)
        self.assertEqual(metric.elapsed_to_endpoint, timedelta(hours=2))
        self.assertEqual(metric.longest_gap, timedelta(hours=1))
        self.assertGreater(metric.trend_per_hour or 0, 0)

    def test_slider_window_changes_every_statistic(self) -> None:
        metric = calculate_metrics(
            self.rows,
            (self.identity,),
            self.start + timedelta(hours=2),
            self.start + timedelta(hours=4),
            reference_time=self.start + timedelta(hours=3),
        )[0]

        self.assertEqual(metric.samples, 3)
        self.assertEqual(metric.median, 20)
        self.assertEqual(metric.before_median, 14)
        self.assertEqual(metric.after_median, 21)
        self.assertEqual(metric.endpoint_value, 22)
        self.assertEqual(metric.elapsed_to_endpoint, timedelta(hours=1))

    def test_empty_series_is_reported_without_fake_zeroes(self) -> None:
        missing = TagIdentity("FLOW-1", "TestHistorian", "IP_ANALOGMAP")
        metric = calculate_metrics(
            self.rows,
            (missing,),
            self.start,
            self.start + timedelta(hours=5),
        )[0]

        self.assertEqual(metric.samples, 0)
        self.assertIsNone(metric.median)
        self.assertIsNone(metric.endpoint_value)
        self.assertIsNone(metric.trend_per_hour)

    def test_discrete_analysis_retains_exact_source_times(self) -> None:
        discrete = TagIdentity("FILTER", "TEST-ALIAS", "IP_DiscreteMap")
        aligned = datetime(2026, 7, 22, 12, 0)
        rows = tuple(
            (
                aligned,
                discrete.tag,
                value,
                "",
                "",
                "",
                discrete.server,
                discrete.map_name,
                aligned.replace(second=second),
            )
            for second, value in ((10, 1), (35, 2), (50, 3))
        )

        points = numeric_series(rows, (discrete,))[discrete.key]

        self.assertEqual(
            [timestamp.second for timestamp, _value in points],
            [10, 35, 50],
        )

    def test_slider_time_conversion_clamps_and_round_trips(self) -> None:
        end = self.start + timedelta(days=10)
        midpoint = slider_position_to_time(self.start, end, 500)

        self.assertEqual(midpoint, self.start + timedelta(days=5))
        self.assertEqual(
            time_to_slider_position(self.start, end, midpoint),
            500,
        )
        self.assertEqual(slider_position_to_time(self.start, end, -50), self.start)
        self.assertEqual(slider_position_to_time(self.start, end, 1100), end)

    def test_chart_downsampling_keeps_endpoints_and_extrema(self) -> None:
        points = tuple(
            (self.start + timedelta(minutes=index), float(index % 9))
            for index in range(500)
        )
        sampled = minmax_downsample(points, 40)

        self.assertLessEqual(len(sampled), 40)
        self.assertEqual(sampled[0], points[0])
        self.assertEqual(sampled[-1], points[-1])
        self.assertEqual(max(value for _time, value in sampled), 8)

    def test_rolling_average_is_trailing_and_retains_source_times(self) -> None:
        points = tuple(
            (
                self.start + timedelta(minutes=index),
                value,
            )
            for index, value in enumerate((1.0, 3.0, 5.0, 7.0))
        )

        averaged = rolling_average(points, 3)

        self.assertEqual(
            [timestamp for timestamp, _value in averaged],
            [timestamp for timestamp, _value in points],
        )
        self.assertEqual(
            [value for _timestamp, value in averaged],
            [1.0, 2.0, 3.0, 5.0],
        )

    def test_discontinuous_points_are_split_at_missing_periods(self) -> None:
        points = tuple(
            (self.start + timedelta(hours=hour), float(hour))
            for hour in (0, 1, 2, 6, 7)
        )

        segments = split_discontinuous_points(points)

        self.assertEqual(
            [[point[0] for point in segment] for segment in segments],
            [
                [points[0][0], points[1][0], points[2][0]],
                [points[3][0], points[4][0]],
            ],
        )

    def test_chart_can_toggle_connections_across_missing_periods(self) -> None:
        app = TagAnalysisApp()
        app.withdraw()
        try:
            _cancel_callbacks(app)
            points = tuple(
                (self.start + timedelta(hours=hour), float(hour))
                for hour in (0, 1, 2, 6, 7)
            )
            app.selected_tags = [self.identity]
            app.chart_identities = (self.identity,)
            app.series_cache = {self.identity.key: list(points)}
            app.last_request = QueryRequest(
                selected_tags=(self.identity,),
                conditions=(Condition(self.identity, ">", 0),),
                start=points[0][0],
                end=points[-1][0],
            )
            app.show_rolling_average_var.set(False)
            app._refresh_chart_visibility_controls()

            self.assertFalse(app.connect_discontinuities_var.get())
            app._refresh_analysis()
            separated_lines = [
                line
                for axis in app.figure.axes
                for line in axis.lines
                if line.get_gid() == f"{self.identity.display} | raw"
            ]
            self.assertEqual(len(separated_lines), 2)

            app.connect_discontinuities_var.set(True)
            app._refresh_analysis()
            connected_lines = [
                line
                for axis in app.figure.axes
                for line in axis.lines
                if line.get_gid() == f"{self.identity.display} | raw"
            ]
            self.assertEqual(len(connected_lines), 1)
        finally:
            app._on_close()

    def test_live_chart_legend_toggle_survives_redraws(self) -> None:
        app = TagAnalysisApp()
        app.withdraw()
        try:
            _cancel_callbacks(app)
            points = tuple(
                (self.start + timedelta(hours=hour), float(hour))
                for hour in range(3)
            )
            app.selected_tags = [self.identity]
            app.chart_identities = (self.identity,)
            app.series_cache = {self.identity.key: list(points)}
            app.last_request = QueryRequest(
                selected_tags=(self.identity,),
                conditions=(Condition(self.identity, ">", 0),),
                start=points[0][0],
                end=points[-1][0],
            )
            app.show_rolling_average_var.set(False)
            app._refresh_chart_visibility_controls()
            app._refresh_analysis()

            self.assertTrue(app.figure.axes[0].get_legend().get_visible())
            app.show_chart_legends_var.set(False)
            app._chart_legend_visibility_changed()
            self.assertFalse(app.figure.axes[0].get_legend().get_visible())

            app._refresh_analysis()
            self.assertFalse(app.figure.axes[0].get_legend().get_visible())
            app.show_chart_legends_var.set(True)
            app._chart_legend_visibility_changed()
            self.assertTrue(app.figure.axes[0].get_legend().get_visible())
        finally:
            app._on_close()

    def test_tag_analysis_exports_the_explore_workbook_format(self) -> None:
        destination = Path(__file__).with_name(
            "_runtime_tag_analysis_export.xlsx"
        )
        destination.unlink(missing_ok=True)
        app = TagAnalysisApp()
        app.withdraw()
        try:
            _cancel_callbacks(app)
            filtered_rows = self.rows[1:]
            app.selected_tags = [self.identity]
            app.raw_rows = filtered_rows
            app.chart_identities = (self.identity,)
            app.custom_excel_tags = (self.identity,)
            app.markers = [
                AnalysisMarker("Event 1", self.start + timedelta(hours=2)),
                AnalysisMarker(
                    "Excluded event",
                    self.start + timedelta(hours=3),
                    include_in_excel=False,
                ),
            ]
            app.last_request = QueryRequest(
                selected_tags=(self.identity,),
                conditions=(Condition(self.identity, ">", 11),),
                start=self.start,
                end=self.start + timedelta(hours=5),
            )
            app.last_summary = QuerySummary(
                result_rows=len(filtered_rows),
                matching_timestamps=len(filtered_rows),
            )
            app._background = lambda job, on_success: on_success(job())

            with (
                patch(
                    "lenz.tag_analysis.app.filedialog.asksaveasfilename",
                    return_value=str(destination),
                ),
                patch("lenz.tag_analysis.app.messagebox.showinfo"),
            ):
                app._export_to_excel()

            workbook = load_workbook(
                destination,
                read_only=False,
                data_only=False,
            )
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
                self.assertEqual(workbook.active.title, "Plots")
                self.assertEqual(
                    workbook["Conditions"]["A2"].value,
                    self.identity.tag,
                )
                self.assertEqual(
                    workbook["Wide Data"].max_row,
                    len(filtered_rows) + 1,
                )
                dictionary_tags = {
                    cell.value
                    for cell in workbook["Tag Dictionary"]["A"]
                }
                self.assertIn("Event: Event 1", dictionary_tags)
                self.assertNotIn("Event: Excluded event", dictionary_tags)
                self.assertIn(
                    "Event: Event 1",
                    {
                        cell.value
                        for cell in workbook["Chart Data"][1]
                    },
                )
            finally:
                workbook.close()
            self.assertEqual(str(app.export_button.cget("state")), "normal")
        finally:
            _cancel_callbacks(app)
            app._on_close()
            destination.unlink(missing_ok=True)

    def test_preprocess_condition_keeps_only_points_after_prior_match(self) -> None:
        trigger = TagIdentity(
            "TRIGGER-1",
            "TestHistorian",
            "IP_ANALOGMAP",
        )
        output_rows = tuple(
            row(
                self.start + timedelta(minutes=index),
                self.identity,
                float(index),
            )
            for index in range(2, 6)
        )
        trigger_rows = (
            row(self.start + timedelta(minutes=1), trigger, 0.0),
            row(self.start + timedelta(minutes=2), trigger, 10.0),
        )
        condition = PreprocessCondition(
            Condition(trigger, ">=", 10.0),
            timedelta(minutes=2),
        )

        filtered = filter_rows_by_preprocess_conditions(
            output_rows,
            trigger_rows,
            (condition,),
        )

        self.assertEqual(
            [item[0] for item in filtered],
            [
                self.start + timedelta(minutes=3),
                self.start + timedelta(minutes=4),
            ],
        )

    def test_preprocess_conditions_use_and_logic(self) -> None:
        first = TagIdentity("TRIGGER-A", "S", "M")
        second = TagIdentity("TRIGGER-B", "S", "M")
        output_rows = (
            row(self.start + timedelta(minutes=3), self.identity, 20),
        )
        trigger_rows = (
            row(self.start + timedelta(minutes=2), first, 1),
            row(self.start + timedelta(minutes=1), second, 0),
        )
        conditions = (
            PreprocessCondition(
                Condition(first, "=", 1),
                timedelta(minutes=5),
            ),
            PreprocessCondition(
                Condition(second, "=", 1),
                timedelta(minutes=5),
            ),
        )

        self.assertEqual(
            filter_rows_by_preprocess_conditions(
                output_rows,
                trigger_rows,
                conditions,
            ),
            (),
        )

    def test_add_condition_accepts_multiple_u_value_style_rows(self) -> None:
        conditions = (
            Condition(self.identity, ">=", 10.0),
            Condition(self.identity, "<=", 20.0),
        )
        app = TagAnalysisApp.__new__(TagAnalysisApp)
        app.conditions = []
        app.preprocess_conditions = []
        app.tags = [self.identity]
        app.wait_window = MagicMock()
        app._refresh_conditions = MagicMock()
        app._invalidate_data = MagicMock()

        with patch(
            "lenz.tag_analysis.app.ConditionDialog",
            return_value=SimpleNamespace(result=conditions),
        ):
            app._add_condition()

        self.assertEqual(app.conditions, list(conditions))
        app._refresh_conditions.assert_called_once_with()

    def test_preprocess_dialog_applies_one_lookback_to_all_rows(self) -> None:
        conditions = (
            Condition(self.identity, ">=", 10.0),
            Condition(self.identity, "<=", 20.0),
        )
        app = TagAnalysisApp.__new__(TagAnalysisApp)
        app.conditions = []
        app.preprocess_conditions = []
        app.tags = [self.identity]
        app.wait_window = MagicMock()
        app._refresh_conditions = MagicMock()
        app._invalidate_data = MagicMock()

        with (
            patch(
                "lenz.tag_analysis.app.ConditionDialog",
                return_value=SimpleNamespace(result=conditions),
            ),
            patch(
                "lenz.tag_analysis.app.simpledialog.askinteger",
                return_value=45,
            ),
        ):
            app._add_preprocess_condition()

        self.assertEqual(
            app.preprocess_conditions,
            [
                PreprocessCondition(conditions[0], timedelta(minutes=45)),
                PreprocessCondition(conditions[1], timedelta(minutes=45)),
            ],
        )
        app._refresh_conditions.assert_called_once_with()

    def test_double_click_edits_same_time_condition_in_place(self) -> None:
        original = Condition(self.identity, ">=", 10.0)
        replacement = Condition(self.identity, "<=", 15.0)
        app = TagAnalysisApp.__new__(TagAnalysisApp)
        app._busy = False
        app.conditions = [original]
        app.preprocess_conditions = []
        app.tags = [self.identity]
        app.condition_tree = MagicMock()
        app.condition_tree.identify_row.return_value = "same:0"
        app.wait_window = MagicMock()
        app._refresh_conditions = MagicMock()
        app._invalidate_data = MagicMock()

        with patch(
            "lenz.tag_analysis.app.ConditionDialog",
            return_value=SimpleNamespace(result=(replacement,)),
        ) as dialog:
            result = app._edit_condition(SimpleNamespace(y=24))

        self.assertEqual(result, "break")
        self.assertEqual(app.conditions, [replacement])
        app.condition_tree.selection_set.assert_called_once_with("same:0")
        self.assertEqual(
            dialog.call_args.kwargs["initial_conditions"],
            (original,),
        )
        app._refresh_conditions.assert_called_once_with()
        app._invalidate_data.assert_called_once_with(
            "Conditions changed; run the analysis again."
        )

    def test_double_click_edits_preprocess_condition_and_lookback(self) -> None:
        original = PreprocessCondition(
            Condition(self.identity, "=", 1.0),
            timedelta(minutes=5),
        )
        replacement = Condition(self.identity, "!=", 0.0)
        app = TagAnalysisApp.__new__(TagAnalysisApp)
        app._busy = False
        app.conditions = []
        app.preprocess_conditions = [original]
        app.tags = [self.identity]
        app.condition_tree = MagicMock()
        app.condition_tree.identify_row.return_value = "pre:0"
        app.wait_window = MagicMock()
        app._refresh_conditions = MagicMock()
        app._invalidate_data = MagicMock()

        with (
            patch(
                "lenz.tag_analysis.app.ConditionDialog",
                return_value=SimpleNamespace(result=(replacement,)),
            ),
            patch.object(
                app,
                "_ask_preprocess_lookback",
                return_value=30,
            ) as ask_lookback,
        ):
            result = app._edit_condition(SimpleNamespace(y=48))

        self.assertEqual(result, "break")
        self.assertEqual(
            app.preprocess_conditions,
            [
                PreprocessCondition(
                    replacement,
                    timedelta(minutes=30),
                )
            ],
        )
        ask_lookback.assert_called_once_with(initialvalue=5)
        app._refresh_conditions.assert_called_once_with()
        app._invalidate_data.assert_called_once_with(
            "Pre-process conditions changed; run the analysis again."
        )

    def test_gui_applies_and_rebuilds_saved_analysis_configuration(self) -> None:
        current = TagIdentity(
            self.identity.tag,
            self.identity.server,
            self.identity.map_name,
            description="Current historian metadata",
            units="degF",
        )
        config = TagAnalysisConfig(
            name="Saved trend review",
            start_text="2026-07-01 00:00:00",
            end_text="2026-07-02 00:00:00",
            selected_tags=(self.identity,),
            conditions=(Condition(self.identity, ">=", 10.0),),
            preprocess_conditions=(
                PreprocessCondition(
                    Condition(self.identity, "<=", 30.0),
                    timedelta(minutes=30),
                ),
            ),
            u_value_equipment_ids=("DEMO-HX-101",),
            markers=(
                AnalysisMarker(
                    "Cleaning event",
                    datetime(2026, 7, 1, 12),
                ),
            ),
            reference_marker_index=0,
            show_rolling_average=False,
            rolling_average_samples=25,
            connect_discontinuities=True,
            chart_visibility=(("degF", False),),
            series_visibility=(SeriesVisibility(self.identity, False),),
        )
        app = TagAnalysisApp()
        app.withdraw()
        try:
            for after_id in app.tk.splitlist(app.tk.call("after", "info")):
                try:
                    _script, callback_kind = app.tk.call(
                        "after",
                        "info",
                        after_id,
                    )
                    if callback_kind == "timer":
                        app.after_cancel(after_id)
                except Exception:
                    continue
            app.tags = [current]

            app._apply_tag_analysis_config(config)

            self.assertEqual(app.selected_tags, [current])
            self.assertEqual(app.u_value_equipment_ids, ["DEMO-HX-101"])
            self.assertEqual(app.conditions[0].identity, current)
            self.assertEqual(
                app.preprocess_conditions[0].condition.identity,
                current,
            )
            self.assertEqual(app.markers, list(config.markers))
            self.assertEqual(app.reference_marker_index, 0)
            self.assertFalse(app.show_rolling_average_var.get())
            self.assertEqual(app.rolling_average_samples_var.get(), 25)
            self.assertTrue(app.connect_discontinuities_var.get())
            self.assertEqual(app.saved_chart_visibility, {"degF": False})
            self.assertEqual(
                app.saved_series_visibility,
                {self.identity.key: False},
            )
            rebuilt = app._current_tag_analysis_config("Saved trend copy")
            self.assertEqual(rebuilt.selected_tags, (current,))
            self.assertEqual(
                rebuilt.u_value_equipment_ids,
                ("DEMO-HX-101",),
            )
            self.assertEqual(rebuilt.chart_visibility, (("degF", False),))
            self.assertTrue(rebuilt.connect_discontinuities)
            self.assertEqual(
                rebuilt.series_visibility,
                (SeriesVisibility(current, False),),
            )
            self.assertGreater(len(app._request().selected_tags), 1)
            self.assertIn(
                "Run the analysis to read fresh historian values",
                app.status_var.get(),
            )
        finally:
            app._on_close()

    def test_custom_chart_markers_are_vertical_event_series(self) -> None:
        app = TagAnalysisApp.__new__(TagAnalysisApp)
        app.markers = [
            AnalysisMarker("Cleaning", self.start + timedelta(hours=2)),
            AnalysisMarker("Rate change", self.start + timedelta(hours=4)),
        ]

        identities, rows = app._marker_plot_data()

        self.assertEqual(len(identities), 2)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(identity.units == "event" for identity in identities))
        self.assertEqual(rows[0][0], self.start + timedelta(hours=2))

    def test_marker_excel_selection_defaults_on_and_persists_opt_out(self) -> None:
        app = TagAnalysisApp.__new__(TagAnalysisApp)
        app.custom_excel_tags = (self.identity,)
        app.markers = [
            AnalysisMarker("Event 1", self.start + timedelta(hours=2)),
            AnalysisMarker("Reference 2", self.start + timedelta(hours=4)),
        ]
        marker_tags, _rows = app._marker_plot_data()

        app._set_custom_excel_tags((self.identity, marker_tags[0]))

        self.assertEqual(app.custom_excel_tags, (self.identity,))
        self.assertTrue(app.markers[0].include_in_excel)
        self.assertFalse(app.markers[1].include_in_excel)
        included_tags, included_rows = app._marker_plot_data(included_only=True)
        self.assertEqual(included_tags, (marker_tags[0],))
        self.assertEqual(len(included_rows), 1)

    def test_app_reads_trigger_history_and_applies_preprocess_window(self) -> None:
        trigger = TagIdentity("TRIGGER-1", "S", "M")
        output_rows = tuple(
            row(
                self.start + timedelta(minutes=index),
                self.identity,
                float(index),
            )
            for index in range(2, 6)
        )
        trigger_rows = (
            row(self.start + timedelta(minutes=1), trigger, 0),
            row(self.start + timedelta(minutes=2), trigger, 10),
        )

        class Cursor:
            def __init__(self, rows):
                self.rows = rows
                self.read = False

            def fetchmany(self, _size):
                if self.read:
                    return []
                self.read = True
                return self.rows

        class Repository:
            def rows_for(self, request):
                keys = {identity.key for identity in request.selected_tags}
                source = (*output_rows, *trigger_rows)
                return [
                    item
                    for item in source
                    if (item[6], item[7], item[1]) in keys
                    and request.start <= item[0] <= request.end
                ]

            def summarize(self, request):
                selected = self.rows_for(request)
                return QuerySummary(
                    len(selected),
                    len({item[0] for item in selected}),
                )

            @contextmanager
            def stream(self, request):
                yield Cursor(self.rows_for(request))

            def close(self):
                pass

        app = TagAnalysisApp()
        app.withdraw()
        original_repository = app.repository
        original_repository.close()
        app.repository = Repository()
        try:
            for after_id in app.tk.splitlist(app.tk.call("after", "info")):
                try:
                    _script, callback_kind = app.tk.call(
                        "after",
                        "info",
                        after_id,
                    )
                    if callback_kind == "timer":
                        app.after_cancel(after_id)
                except Exception:
                    continue
            app.selected_tags = [self.identity]
            app.preprocess_conditions = [
                PreprocessCondition(
                    Condition(trigger, ">=", 10),
                    timedelta(minutes=2),
                )
            ]
            app.start_var.set(
                (self.start + timedelta(minutes=2)).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
            )
            app.end_var.set(
                (self.start + timedelta(minutes=5)).strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
            )
            app._background = lambda job, on_success: on_success(job())

            app._run_analysis()

            self.assertEqual(
                [item[0] for item in app.raw_rows],
                [
                    self.start + timedelta(minutes=3),
                    self.start + timedelta(minutes=4),
                ],
            )
            self.assertEqual(app.last_summary.result_rows, 2)
            self.assertIn("pre-process kept 2 of 4", app.status_var.get())
        finally:
            app._on_close()

    def test_gui_recalculates_source_and_formula_metrics_after_slider_move(self) -> None:
        app = TagAnalysisApp()
        app.withdraw()
        try:
            for after_id in app.tk.splitlist(app.tk.call("after", "info")):
                try:
                    _script, callback_kind = app.tk.call(
                        "after",
                        "info",
                        after_id,
                    )
                except Exception:
                    continue
                if callback_kind == "timer":
                    app.after_cancel(after_id)
            pressure = TagIdentity(
                "PRESS-1",
                "TestHistorian",
                "IP_ANALOGMAP",
                units="psig",
            )
            pressure_rows = tuple(
                row(
                    self.start + timedelta(hours=index),
                    pressure,
                    value,
                )
                for index, value in enumerate((100, 102, 104, 106, 108, 110))
            )
            combined_rows = (*self.rows, *pressure_rows)
            app.selected_tags = [self.identity, pressure]
            trigger = TagIdentity(
                "TRIGGER-1",
                "TestHistorian",
                "IP_ANALOGMAP",
            )
            app.conditions = [Condition(self.identity, ">", 0)]
            app.preprocess_conditions = [
                PreprocessCondition(
                    Condition(trigger, "=", 1),
                    timedelta(minutes=30),
                )
            ]
            app._refresh_conditions()
            app.formulas = [
                FormulaDefinition(
                    "double-temp",
                    "Double temperature",
                    "x * 2",
                    "degF",
                    (FormulaVariable("x", self.identity),),
                )
            ]
            app.markers = [
                AnalysisMarker(
                    "Cleaning",
                    self.start + timedelta(hours=3),
                )
            ]
            app.reference_marker_index = 0
            request = QueryRequest(
                selected_tags=(self.identity, pressure),
                conditions=(),
                start=self.start,
                end=self.start + timedelta(hours=5),
            )

            app._analysis_loaded(
                (
                    request,
                    QuerySummary(result_rows=12, matching_timestamps=6),
                    combined_rows,
                )
            )
            app.slider_start_var.set(400)
            app.slider_end_var.set(800)
            app._refresh_analysis()
            app.update_idletasks()

            metric_rows = [
                app.metrics_tree.item(item, "values")
                for item in app.metrics_tree.get_children()
            ]
            metrics_by_tag = {item[0]: item for item in metric_rows}
            self.assertEqual(len(metric_rows), 3)
            self.assertEqual(metrics_by_tag["TEMP-1"][2], "3")
            self.assertEqual(metrics_by_tag["TEMP-1"][3], "20")
            self.assertEqual(
                metrics_by_tag["Double temperature"][3],
                "40",
            )
            zoom_start = self.start + timedelta(hours=1)
            zoom_end = self.start + timedelta(hours=3)
            zoom_axis = app.figure.axes[-1]
            zoom_axis.set_xlim(zoom_start, zoom_end)
            self.assertIsNotNone(app._chart_xlim_after_id)
            app.after_cancel(app._chart_xlim_after_id)
            app._apply_chart_xlim_to_sliders()
            self.assertAlmostEqual(app.slider_start_var.get(), 200.0)
            self.assertAlmostEqual(app.slider_end_var.get(), 600.0)
            zoomed_metric_rows = [
                app.metrics_tree.item(item, "values")
                for item in app.metrics_tree.get_children()
            ]
            zoomed_metrics = {
                item[0]: item
                for item in zoomed_metric_rows
            }
            self.assertEqual(zoomed_metrics["TEMP-1"][2], "3")
            self.assertEqual(zoomed_metrics["TEMP-1"][3], "14")
            chart_xlim = app.figure.axes[-1].get_xlim()
            self.assertAlmostEqual(
                chart_xlim[0],
                date2num(zoom_start),
            )
            self.assertAlmostEqual(
                chart_xlim[1],
                date2num(zoom_end),
            )
            self.assertIs(app.figure.axes[-1], zoom_axis)
            self.assertEqual(
                [
                    app.notebook.tab(index, "text")
                    for index in range(app.notebook.index("end"))
                ],
                ["Tag Setup", "Analysis"],
            )
            self.assertEqual(app.notebook.index("current"), 1)
            self.assertEqual(len(app.figure.axes), 2)
            self.assertEqual(
                set(app.chart_visibility_vars),
                {"degF", "psig"},
            )
            self.assertEqual(
                set(app.series_visibility_vars),
                {
                    self.identity.key,
                    pressure.key,
                    app.formulas[0].identity.key,
                },
            )
            app.series_visibility_vars[self.identity.key].set(False)
            app._series_chart_visibility_changed(self.identity)
            self.assertTrue(app.chart_visibility_vars["degF"].get())
            self.assertFalse(
                app.saved_series_visibility[self.identity.key]
            )
            app.after_cancel(app._recalculate_after_id)
            app._recalculate_after_id = None
            app._refresh_analysis()
            temperature_axis = next(
                axis
                for axis in app.figure.axes
                if axis.get_ylabel() == "degF"
            )
            temperature_labels = temperature_axis.get_legend_handles_labels()[1]
            self.assertFalse(
                any(label.startswith("TEMP-1") for label in temperature_labels)
            )
            self.assertTrue(
                any(
                    label.startswith("Double temperature")
                    for label in temperature_labels
                )
            )
            app.series_visibility_vars[self.identity.key].set(True)
            app._series_chart_visibility_changed(self.identity)
            app.after_cancel(app._recalculate_after_id)
            app._recalculate_after_id = None
            app.chart_visibility_vars["psig"].set(False)
            app._refresh_analysis()
            self.assertEqual(len(app.figure.axes), 1)
            app.chart_visibility_vars["psig"].set(True)
            app._refresh_analysis()
            self.assertEqual(len(app.figure.axes), 2)
            self.assertEqual(len(app._page_wheel_bindings), 3)
            try:
                app.attributes("-alpha", 0.0)
            except tk.TclError:
                pass
            app.geometry("900x600+0+0")
            app.deiconify()
            app.update()
            app.notebook.select(app.analysis_tab)
            app.update_idletasks()
            app.analysis_page._sync()
            app.analysis_page.canvas.yview_moveto(0)
            before_scroll = app.analysis_page.canvas.yview()[0]
            result = app._on_active_page_mousewheel(
                SimpleNamespace(
                    delta=-120,
                    num=None,
                    widget=app.chart_canvas.get_tk_widget(),
                )
            )
            after_scroll = app.analysis_page.canvas.yview()[0]
            self.assertEqual(result, "break")
            self.assertGreater(after_scroll, before_scroll)
            condition_rows = [
                app.condition_tree.item(item, "values")
                for item in app.condition_tree.get_children()
            ]
            self.assertEqual(condition_rows[0][0], "Same time")
            self.assertEqual(condition_rows[1][0], "Pre-process")
            self.assertEqual(condition_rows[1][4], "30 min")
            chart_labels = [
                line.get_label()
                for axis in app.figure.axes
                for line in axis.lines
            ]
            self.assertIn("TEMP-1 raw", chart_labels)
            self.assertIn(
                "TEMP-1 (15-sample rolling average)",
                chart_labels,
            )
            raw_line = next(
                line
                for axis in app.figure.axes
                for line in axis.lines
                if line.get_label() == "TEMP-1 raw"
            )
            self.assertLess(raw_line.get_alpha(), 0.5)
            app._open_custom_charts()
            self.assertIsNotNone(app.custom_plot_window)
            self.assertIn(
                ("MANUAL", "MARKER_000", "Event: Cleaning"),
                app.custom_plot_window.tag_vars,
            )
        finally:
            if app._recalculate_after_id is not None:
                app.after_cancel(app._recalculate_after_id)
                app._recalculate_after_id = None
            app._close_custom_plot()
            app._on_close()


if __name__ == "__main__":
    unittest.main()
