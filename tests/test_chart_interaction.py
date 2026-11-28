from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
import time
import tkinter as tk
from unittest.mock import patch

import numpy as np
from matplotlib.backend_bases import MouseEvent
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.dates import date2num
from matplotlib.figure import Figure

from lenz.chart_interaction import MatplotlibValueInspector
from lenz.models import TagIdentity
from lenz.plotting import CHART_MODE_SEPARATE, PlotDialog, plot_series


class MatplotlibValueInspectorTests(unittest.TestCase):
    def test_dense_hover_uses_indexed_lookup_and_returns_exact_value(self):
        figure = Figure(figsize=(6, 4), dpi=100)
        canvas = FigureCanvasAgg(figure)
        axis = figure.add_subplot(111)
        x_values = np.arange(100_000, dtype=float)
        y_values = np.sin(x_values / 500.0) * 10.0
        line = axis.plot(x_values, y_values, label="Dense trend")[0]
        line.set_gid("Dense trend")
        axis.set_xlim(67_800, 67_980)
        canvas.draw()
        inspector = MatplotlibValueInspector(canvas, figure)
        index = 67_890
        x, y = axis.transData.transform((x_values[index], y_values[index]))
        event = MouseEvent("motion_notify_event", canvas, x, y)

        with patch.object(
            line,
            "contains",
            side_effect=AssertionError("dense hover must not scan every point"),
        ):
            candidate = inspector._nearest(event)

        self.assertIsNotNone(candidate)
        self.assertEqual(candidate[3], index)
        self.assertAlmostEqual(float(candidate[4][1]), float(y_values[index]))

    def test_dense_hover_does_not_bridge_a_nan_gap(self):
        figure = Figure(figsize=(6, 4), dpi=100)
        canvas = FigureCanvasAgg(figure)
        axis = figure.add_subplot(111)
        x_values = np.arange(2_000, dtype=float)
        y_values = np.zeros_like(x_values)
        y_values[900:1_100] = np.nan
        axis.plot(x_values, y_values, label="Gapped trend")
        canvas.draw()
        inspector = MatplotlibValueInspector(canvas, figure)
        x, y = axis.transData.transform((1_000.0, 0.0))

        candidate = inspector._nearest(
            MouseEvent("motion_notify_event", canvas, x, y)
        )

        self.assertIsNone(candidate)

    def test_dense_hover_stays_responsive_after_cache_warmup(self):
        figure = Figure(figsize=(8, 5), dpi=100)
        canvas = FigureCanvasAgg(figure)
        axis = figure.add_subplot(111)
        x_values = np.arange(50_000, dtype=float)
        for series in range(8):
            axis.plot(
                x_values,
                np.sin(x_values / 600.0 + series),
                label=f"Series {series}",
            )
        canvas.draw()
        inspector = MatplotlibValueInspector(canvas, figure)
        x, y = axis.transData.transform((25_000.0, 0.0))
        event = MouseEvent("motion_notify_event", canvas, x, y)
        inspector._nearest(event)

        started = time.perf_counter()
        for _ in range(30):
            inspector._nearest(event)
        average_seconds = (time.perf_counter() - started) / 30

        self.assertLess(average_seconds, 0.02)

    def test_hover_remains_fast_and_accurate_across_nan_gap_breaks(self):
        figure = Figure(figsize=(5, 3), dpi=100)
        canvas = FigureCanvasAgg(figure)
        axis = figure.add_subplot(111)
        tag = TagIdentity("FLOW", "S", "M", units="lb/h")
        start = datetime(2026, 7, 29, 7, 0)
        times = [
            start + timedelta(minutes=minute)
            for minute in (0, 1, 2, 10, 11)
        ]
        values = [1.0, 2.0, 3.0, 4.0, 5.0]
        rows = [
            (timestamp, tag.tag, value, tag.units, "", "", tag.server, tag.map_name)
            for timestamp, value in zip(times, values)
        ]
        plot_times, plot_values = plot_series(
            rows,
            (tag,),
            condition_ranges=((times[0], times[2]), (times[3], times[4])),
        )[tag.key]
        dialog = SimpleNamespace(_series_style=lambda _tag: "line")
        PlotDialog._draw_series(
            dialog,
            axis,
            tag,
            plot_times,
            plot_values,
            color="#1F77B4",
            linewidth=1.5,
            marker=None,
            linestyle="-",
            connect_discontinuities=False,
        )
        axis.set_ylabel(tag.units)
        self.assertEqual(len(axis.lines), 1)
        canvas.draw()
        inspector = MatplotlibValueInspector(canvas, figure)

        x, y = axis.transData.transform((date2num(times[-1]), 5.0))
        inspector._on_motion(MouseEvent("motion_notify_event", canvas, x, y))

        self.assertIsNotNone(inspector.annotation)
        self.assertIn("Time: 2026-07-29 07:11:00", inspector.annotation.get_text())
        self.assertIn("Value: 5 [lb/h]", inspector.annotation.get_text())

    def test_hover_shows_series_time_value_and_axis_unit(self):
        figure = Figure(figsize=(5, 3), dpi=100)
        canvas = FigureCanvasAgg(figure)
        axis = figure.add_subplot(111)
        start = datetime(2026, 7, 29, 7, 0)
        times = [start, start + timedelta(minutes=1)]
        line = axis.plot(times, [10.0, 12.5], label="Flow")[0]
        line.set_gid("Flow 1")
        axis.set_ylabel("LBS/HR")
        canvas.draw()
        inspector = MatplotlibValueInspector(canvas, figure)

        x, y = axis.transData.transform((date2num(times[1]), 12.5))
        inspector._on_motion(
            MouseEvent("motion_notify_event", canvas, x, y)
        )

        self.assertIsNotNone(inspector.annotation)
        self.assertTrue(inspector.annotation.get_visible())
        self.assertEqual(
            inspector.annotation.get_text(),
            "Flow 1\n"
            "Time: 2026-07-29 07:01:00\n"
            "Value: 12.5 [LBS/HR]",
        )

    def test_hover_remains_available_after_figure_redraw(self):
        figure = Figure(figsize=(5, 3), dpi=100)
        canvas = FigureCanvasAgg(figure)
        inspector = MatplotlibValueInspector(canvas, figure)
        axis = figure.add_subplot(111)
        line = axis.plot([1.0, 2.0], [3.0, 4.0], label="First")[0]
        line.set_gid("First")
        canvas.draw()
        x, y = axis.transData.transform((2.0, 4.0))
        inspector._on_motion(
            MouseEvent("motion_notify_event", canvas, x, y)
        )
        first_annotation = inspector.annotation

        figure.clear()
        axis = figure.add_subplot(111)
        line = axis.plot([5.0, 6.0], [7.0, 8.0], label="Second")[0]
        line.set_gid("Second")
        canvas.draw()
        x, y = axis.transData.transform((6.0, 8.0))
        inspector._on_motion(
            MouseEvent("motion_notify_event", canvas, x, y)
        )

        self.assertIsNot(inspector.annotation, first_annotation)
        self.assertIn("Second", inspector.annotation.get_text())
        self.assertIn("Value: 8", inspector.annotation.get_text())

    def test_hover_remains_available_after_axes_are_cleared(self):
        figure = Figure(figsize=(5, 3), dpi=100)
        canvas = FigureCanvasAgg(figure)
        axis = figure.add_subplot(111)
        inspector = MatplotlibValueInspector(canvas, figure)
        line = axis.plot([1.0, 2.0], [3.0, 4.0], label="Before")[0]
        line.set_gid("Before")
        canvas.draw()
        x, y = axis.transData.transform((2.0, 4.0))
        inspector._on_motion(
            MouseEvent("motion_notify_event", canvas, x, y)
        )
        first_annotation = inspector.annotation

        axis.clear()
        line = axis.plot([5.0, 6.0], [7.0, 8.0], label="After")[0]
        line.set_gid("After")
        canvas.draw()
        x, y = axis.transData.transform((6.0, 8.0))
        inspector._on_motion(
            MouseEvent("motion_notify_event", canvas, x, y)
        )

        self.assertIsNot(inspector.annotation, first_annotation)
        self.assertIn("After", inspector.annotation.get_text())

    def test_hover_card_stays_inside_axes_without_changing_chart_layout(self):
        figure = Figure(figsize=(6, 4), dpi=100, constrained_layout=True)
        canvas = FigureCanvasAgg(figure)
        axis = figure.add_subplot(111)
        line = axis.plot(
            [0.0, 10.0],
            [0.0, 10.0],
            label="Calculated U",
        )[0]
        line.set_gid("Calculated U")
        axis.set_ylabel("U (Btu/hr-ft²-°F)")
        canvas.draw()
        inspector = MatplotlibValueInspector(canvas, figure)
        original_position = axis.get_position().bounds

        for x_value, y_value in ((0.0, 0.0), (10.0, 10.0)):
            with self.subTest(point=(x_value, y_value)):
                x, y = axis.transData.transform((x_value, y_value))
                inspector._on_motion(
                    MouseEvent("motion_notify_event", canvas, x, y)
                )
                canvas.draw()
                renderer = canvas.get_renderer()
                card_bounds = inspector.annotation.get_window_extent(renderer)
                axis_bounds = axis.bbox
                self.assertGreaterEqual(card_bounds.x0, axis_bounds.x0 - 1)
                self.assertGreaterEqual(card_bounds.y0, axis_bounds.y0 - 1)
                self.assertLessEqual(card_bounds.x1, axis_bounds.x1 + 1)
                self.assertLessEqual(card_bounds.y1, axis_bounds.y1 + 1)
                self.assertFalse(inspector.annotation.get_in_layout())
                self.assertFalse(inspector.marker.get_in_layout())
                for actual, expected in zip(
                    axis.get_position().bounds,
                    original_position,
                ):
                    self.assertAlmostEqual(actual, expected, places=6)

    def test_repeated_hover_on_same_point_does_not_redraw(self):
        figure = Figure(figsize=(5, 3), dpi=100)
        canvas = FigureCanvasAgg(figure)
        axis = figure.add_subplot(111)
        axis.plot([1.0, 2.0], [3.0, 4.0], label="Flow")
        canvas.draw()
        inspector = MatplotlibValueInspector(canvas, figure)
        x, y = axis.transData.transform((2.0, 4.0))
        event = MouseEvent("motion_notify_event", canvas, x, y)

        with patch.object(canvas, "draw_idle") as draw_idle:
            inspector._on_motion(event)
            draw_idle.reset_mock()
            inspector._on_motion(event)
            draw_idle.assert_not_called()

    def test_moving_hover_uses_blitting_instead_of_full_redraws(self):
        figure = Figure(figsize=(8, 5), dpi=100, constrained_layout=True)
        canvas = FigureCanvasAgg(figure)
        axis = figure.add_subplot(211)
        figure.add_subplot(212, sharex=axis)
        x_values = np.arange(5_000, dtype=float)
        y_values = 50.0 + np.sin(x_values / 100.0)
        axis.plot(x_values, y_values, label="Calculated U")
        canvas.draw()
        inspector = MatplotlibValueInspector(canvas, figure)

        with (
            patch.object(canvas, "draw_idle") as draw_idle,
            patch.object(canvas, "blit", wraps=canvas.blit) as blit,
        ):
            for index in (1_000, 2_000, 3_000):
                x, y = axis.transData.transform(
                    (x_values[index], y_values[index])
                )
                inspector._on_motion(
                    MouseEvent("motion_notify_event", canvas, x, y)
                )

            draw_idle.assert_not_called()
            self.assertGreaterEqual(blit.call_count, 3)

    def test_chart_customizer_has_toolbars_and_hover_values(self):
        root = tk.Tk()
        root.withdraw()
        start = datetime(2026, 7, 29, 7, 0)
        tag = TagIdentity(
            tag="TEST-FIC-008",
            server="TestHistorian",
            map_name="UNIQ_ANALOGPVMAP",
            units="LBS/HR",
        )
        rows = (
            (
                start,
                tag.tag,
                100.0,
                tag.units,
                "",
                "",
                tag.server,
                tag.map_name,
                start,
            ),
            (
                start + timedelta(minutes=1),
                tag.tag,
                125.0,
                tag.units,
                "",
                "",
                tag.server,
                tag.map_name,
                start + timedelta(minutes=1),
            ),
        )
        dialog = PlotDialog(
            root,
            rows=rows,
            tags=(tag,),
            selected_tags=(tag,),
            excel_selected_tags=(tag,),
            chart_mode=CHART_MODE_SEPARATE,
            on_selection_changed=lambda _value: None,
            on_mode_changed=lambda _value: None,
        )
        dialog.withdraw()
        try:
            self.assertIs(dialog.canvas.toolbar, dialog.python_toolbar)
            self.assertIs(dialog.excel_canvas.toolbar, dialog.excel_toolbar)
            axis = dialog.figure.axes[0]
            dialog.canvas.draw()
            x, y = axis.transData.transform(
                (date2num(start + timedelta(minutes=1)), 125.0)
            )
            dialog.python_value_inspector._on_motion(
                MouseEvent("motion_notify_event", dialog.canvas, x, y)
            )
            self.assertIn(
                "Value: 125 [LBS/HR]",
                dialog.python_value_inspector.annotation.get_text(),
            )
            self.assertEqual(dialog.notebook.tab(1, "text"), "Excel preview")
            dialog.notebook.select(1)
            dialog.update_idletasks()
            dialog._sync_footer_status()
            self.assertFalse(dialog.footer_action_button.winfo_manager())
            dialog.notebook.select(0)
            dialog.update_idletasks()
            dialog._sync_footer_status()
            self.assertTrue(dialog.footer_action_button.winfo_manager())
            self.assertEqual(
                dialog.footer_action_button.cget("text"),
                "Save Python chart…",
            )
        finally:
            dialog.destroy()
            root.destroy()

    def test_excel_tab_exposes_the_parent_workbook_export(self):
        root = tk.Tk()
        root.withdraw()
        exported: list[bool] = []
        tag = TagIdentity("FLOW", "S", "M", units="lb/h")
        timestamp = datetime(2026, 7, 29, 7, 0)
        dialog = PlotDialog(
            root,
            rows=((timestamp, "FLOW", 1.0, "lb/h", "", "", "S", "M"),),
            tags=(tag,),
            selected_tags=(tag,),
            excel_selected_tags=(tag,),
            chart_mode=CHART_MODE_SEPARATE,
            on_selection_changed=lambda _value: None,
            on_mode_changed=lambda _value: None,
            on_excel_export=lambda: exported.append(True),
        )
        dialog.withdraw()
        try:
            self.assertEqual(
                dialog.notebook.tab(1, "text"),
                "Excel preview and export",
            )
            dialog.notebook.select(1)
            dialog.update_idletasks()
            dialog._sync_footer_status()
            self.assertTrue(dialog.footer_action_button.winfo_manager())
            self.assertEqual(
                dialog.footer_action_button.cget("text"),
                "Export Excel workbook…",
            )
            dialog.set_excel_export_busy(True)
            self.assertEqual(
                str(dialog.footer_action_button.cget("state")),
                "disabled",
            )
            dialog.footer_action_button.invoke()
            self.assertEqual(exported, [])
            dialog.set_excel_export_busy(False)
            self.assertEqual(
                str(dialog.footer_action_button.cget("state")),
                "normal",
            )
            dialog.footer_action_button.invoke()
            self.assertEqual(exported, [True])
        finally:
            dialog.destroy()
            root.destroy()

    def test_chart_customizer_legend_toggles_hide_and_restore_legends(self):
        root = tk.Tk()
        root.withdraw()
        timestamp = datetime(2026, 7, 29, 7, 0)
        tag = TagIdentity("FLOW", "S", "M", units="lb/h")
        dialog = PlotDialog(
            root,
            rows=((timestamp, "FLOW", 1.0, "lb/h", "", "", "S", "M"),),
            tags=(tag,),
            selected_tags=(tag,),
            excel_selected_tags=(tag,),
            chart_mode=CHART_MODE_SEPARATE,
            on_selection_changed=lambda _value: None,
            on_mode_changed=lambda _value: None,
        )
        dialog.withdraw()
        try:
            self.assertIsNotNone(dialog.figure.axes[0].get_legend())
            self.assertIsNotNone(dialog.excel_figure.axes[0].get_legend())

            dialog.python_show_legend_var.set(False)
            dialog._update_plot()
            self.assertEqual(dialog._current_python_options().legend, "None")
            self.assertTrue(
                all(axis.get_legend() is None for axis in dialog.figure.axes)
            )
            self.assertEqual(dialog.figure.legends, [])

            dialog.excel_show_legend_var.set(False)
            dialog._update_excel_preview()
            self.assertEqual(dialog._current_excel_options().legend, "None")
            self.assertTrue(
                all(axis.get_legend() is None for axis in dialog.excel_figure.axes)
            )

            dialog.python_show_legend_var.set(True)
            dialog._update_plot()
            dialog.excel_show_legend_var.set(True)
            dialog._update_excel_preview()
            self.assertIsNotNone(dialog.figure.axes[0].get_legend())
            self.assertIsNotNone(dialog.excel_figure.axes[0].get_legend())
        finally:
            dialog.destroy()
            root.destroy()

    def test_chart_customizer_renders_text_only_data_as_labeled_events(self):
        root = tk.Tk()
        root.withdraw()
        timestamp = datetime(2026, 7, 22, 12, 0)
        event = TagIdentity(
            tag="Imported: Change",
            server="Imported",
            map_name="Operator events",
            numeric=False,
        )
        rows = (
            (
                timestamp,
                event.tag,
                "F31",
                "",
                "",
                "",
                event.server,
                event.map_name,
                timestamp,
            ),
        )
        dialog = PlotDialog(
            root,
            rows=rows,
            tags=(event,),
            selected_tags=(event,),
            chart_mode=CHART_MODE_SEPARATE,
            on_selection_changed=lambda _value: None,
            on_mode_changed=lambda _value: None,
        )
        dialog.withdraw()
        try:
            axis = dialog.figure.axes[0]
            self.assertEqual(dialog.excel_tags, ())
            self.assertEqual(axis.texts[0].get_text(), "Imported: Change: F31")
            self.assertIn("Text: F31", axis.lines[0].get_gid())
        finally:
            dialog.destroy()
            root.destroy()

    def test_excel_controls_and_variable_styles_are_reachable_at_1024x768(self):
        root = tk.Tk()
        root.geometry("1x1+1100+800")
        start = datetime(2026, 7, 29, 7, 0)
        tag = TagIdentity(
            tag="142-VERY-LONG-TAG-IDENTITY-260",
            server="TestHistorian",
            map_name="UNIQ_ANALOGPVMAP",
            units="LBS/HR",
        )
        rows = (
            (
                start,
                tag.tag,
                100.0,
                tag.units,
                "",
                "",
                tag.server,
                tag.map_name,
                start,
            ),
        )
        dialog = PlotDialog(
            root,
            rows=rows,
            tags=(tag,),
            selected_tags=(tag,),
            excel_selected_tags=(tag,),
            chart_mode=CHART_MODE_SEPARATE,
            on_selection_changed=lambda _value: None,
            on_mode_changed=lambda _value: None,
        )
        try:
            dialog.geometry("1024x768+0+0")
            dialog.deiconify()
            dialog.notebook.select(1)
            dialog.update()
            variable_shell = dialog.excel_selector_canvas.master
            dialog.excel_selector_page.scroll_to_widget(variable_shell)
            self.assertTrue(
                dialog.excel_selector_page.widget_is_fully_visible(
                    variable_shell
                )
            )
            scroll_region = tuple(
                float(value)
                for value in dialog.excel_selector_canvas.cget(
                    "scrollregion"
                ).split()
            )
            self.assertGreater(
                scroll_region[2],
                dialog.excel_selector_canvas.winfo_width(),
            )
        finally:
            dialog.destroy()
            root.destroy()


if __name__ == "__main__":
    unittest.main()
