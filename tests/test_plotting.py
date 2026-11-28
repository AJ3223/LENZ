from __future__ import annotations

import math
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from matplotlib.figure import Figure

from lenz.models import TagIdentity
from lenz.plotting import (
    CHART_MODE_PAIRED,
    EXCEL_LAYOUT_INDEXED,
    EXCEL_LAYOUT_PAIRED,
    ExcelPlotOptions,
    MAX_PLOT_UNITS,
    MAX_PLOT_VARIABLES,
    PlotDialog,
    PythonPlotOptions,
    excel_chart_groups,
    fraction_index_range,
    _time_bounds,
    group_tags_by_unit,
    indexed_values,
    line_style,
    limit_plot_tags,
    normalized_chart_mode,
    plot_events,
    plot_series,
    palette_colors,
)


class PlottingTests(unittest.TestCase):
    def test_long_rows_are_grouped_by_exact_tag_identity(self) -> None:
        first = datetime(2026, 7, 1, 0, 0)
        second = datetime(2026, 7, 1, 0, 1)
        flow = TagIdentity("FLOW", "S", "M", units="lb/h")
        temperature = TagIdentity("TEMP", "S", "M", units="degF")
        rows = [
            (first, "FLOW", 10.0, "lb/h", "", "", "S", "M"),
            (first, "TEMP", 200.0, "degF", "", "", "S", "M"),
            (second, "FLOW", 11.0, "lb/h", "", "", "S", "M"),
            (second, "TEMP", None, "degF", "", "", "S", "M"),
            (second, "FLOW", 999.0, "lb/h", "", "", "OTHER", "M"),
        ]

        series = plot_series(rows, (flow, temperature))

        self.assertEqual(series[flow.key], ([first, second], [10.0, 11.0]))
        self.assertEqual(series[temperature.key], ([first], [200.0]))

    def test_text_variables_become_timestamped_events(self) -> None:
        text_tag = TagIdentity(
            "Quality: Grade",
            "Quality",
            "Imported",
            source_kind="import",
            numeric=False,
        )
        rows = [
            (
                datetime(2026, 7, 1),
                text_tag.tag,
                "A",
                "",
                "",
                "",
                text_tag.server,
                text_tag.map_name,
            )
        ]

        self.assertEqual(plot_series(rows, (text_tag,)), {})
        self.assertEqual(
            plot_events(rows, (text_tag,))[text_tag.key],
            ([datetime(2026, 7, 1)], ["A"]),
        )

    def test_text_events_do_not_consume_a_numeric_unit_panel(self) -> None:
        numeric_tags = tuple(
            TagIdentity(f"TAG-{index}", "S", "M", units=f"unit-{index}")
            for index in range(MAX_PLOT_UNITS)
        )
        event = TagIdentity(
            "Imported: Change",
            "Imported",
            "Events",
            numeric=False,
        )

        selected, omitted = limit_plot_tags((*numeric_tags, event))

        self.assertEqual(selected, (*numeric_tags, event))
        self.assertEqual(omitted, 0)

    def test_text_event_marker_shows_value_on_line_and_label(self) -> None:
        event = TagIdentity(
            "Imported: Change",
            "Imported",
            "Events",
            numeric=False,
        )
        axis = Figure().subplots()

        line = PlotDialog._draw_text_events(
            axis,
            event,
            [datetime(2026, 7, 22, 12, 0)],
            ["F31"],
            color="#1F77B4",
            linewidth=1.5,
            linestyle="--",
            show_labels=True,
        )

        self.assertIsNotNone(line)
        self.assertIn("Text: F31", line.get_gid())
        self.assertEqual(axis.texts[0].get_text(), "Imported: Change: F31")

    def test_tags_are_grouped_by_unit_for_independent_axes(self) -> None:
        flow_a = TagIdentity("FLOW-A", "S", "M", units="lb/h")
        temperature = TagIdentity("TEMP", "S", "M", units="degF")
        flow_b = TagIdentity("FLOW-B", "S", "M", units="lb/h")

        groups = group_tags_by_unit((flow_a, temperature, flow_b))

        self.assertEqual(list(groups), ["lb/h", "degF"])
        self.assertEqual(groups["lb/h"], [flow_a, flow_b])
        self.assertEqual(groups["degF"], [temperature])

    def test_vertical_event_series_overlay_every_regular_chart_group(self) -> None:
        flow = TagIdentity("FLOW", "S", "M", units="lb/h")
        temperature = TagIdentity("TEMP", "S", "M", units="degF")
        event_a = TagIdentity("EVENT-A", "MANUAL", "A", units="event")
        event_b = TagIdentity("EVENT-B", "MANUAL", "B", units="event")
        styles = {
            event_a.key: "vertical",
            event_b.key: "vertical",
        }

        groups = excel_chart_groups(
            (flow, temperature, event_a, event_b),
            ExcelPlotOptions(layout=EXCEL_LAYOUT_PAIRED),
            styles,
        )

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].primary_unit, "lb/h")
        self.assertEqual(groups[0].secondary_unit, "degF")
        self.assertEqual(
            groups[0].primary_tags,
            (flow, event_a, event_b),
        )
        self.assertEqual(groups[0].secondary_tags, (temperature,))

    def test_non_finite_values_are_not_plotted(self) -> None:
        tag = TagIdentity("FLOW", "S", "M", units="lb/h")
        rows = [
            (datetime(2026, 7, 1), "FLOW", float("nan"), "", "", "", "S", "M"),
            (datetime(2026, 7, 1, 0, 1), "FLOW", float("inf"), "", "", "", "S", "M"),
        ]

        self.assertEqual(plot_series(rows, (tag,))[tag.key], ([], []))

    def test_discrete_series_uses_exact_source_transition_times(self) -> None:
        aligned = datetime(2026, 7, 22, 12, 0)
        discrete = TagIdentity("FILTER", "TEST-ALIAS", "IP_DiscreteMap")
        rows = [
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
        ]

        times, values = plot_series(rows, (discrete,))[discrete.key]

        self.assertEqual([timestamp.second for timestamp in times], [10, 35, 50])
        self.assertEqual(values, [1.0, 2.0, 3.0])

    def test_discrete_line_uses_post_transition_step_rendering(self) -> None:
        discrete = TagIdentity("FILTER", "TEST-ALIAS", "IP_DiscreteMap")
        axis = Figure().subplots()
        dialog = SimpleNamespace(_series_style=lambda _tag: "line")

        line = PlotDialog._draw_series(
            dialog,
            axis,
            discrete,
            [datetime(2026, 7, 22, 12, 0), datetime(2026, 7, 22, 12, 1)],
            [1.0, 2.0],
            color="#1F77B4",
            linewidth=1.5,
            marker=None,
            linestyle="-",
        )

        self.assertEqual(line.get_drawstyle(), "steps-post")

    def test_python_lines_break_only_between_condition_matching_runs(self) -> None:
        tag = TagIdentity("FLOW", "S", "M", units="lb/h")
        start = datetime(2026, 7, 22, 12, 0)
        times = [
            start + timedelta(minutes=minute)
            for minute in (0, 1, 2, 10, 11)
        ]
        values = [1.0, 2.0, 3.0, 4.0, 5.0]
        rows = [
            (timestamp, tag.tag, value, tag.units, "", "", tag.server, tag.map_name)
            for timestamp, value in zip(times, values)
        ]

        uninterrupted_times, uninterrupted_values = plot_series(rows, (tag,))[tag.key]

        self.assertEqual(uninterrupted_times, times)
        self.assertEqual(uninterrupted_values, values)

        separated_times, separated_values = plot_series(
            rows,
            (tag,),
            condition_ranges=(
                (times[0], times[2]),
                (times[3], times[4]),
            ),
        )[tag.key]
        dialog = SimpleNamespace(_series_style=lambda _tag: "line")
        separated_axis = Figure().subplots()

        PlotDialog._draw_series(
            dialog,
            separated_axis,
            tag,
            separated_times,
            separated_values,
            color="#1F77B4",
            linewidth=1.5,
            marker=None,
            linestyle="-",
            connect_discontinuities=False,
        )

        self.assertFalse(PythonPlotOptions().connect_discontinuities)
        self.assertEqual(len(separated_axis.lines), 1)
        self.assertEqual(
            list(separated_axis.lines[0].get_xdata()),
            [*times[:3], times[3], *times[3:]],
        )
        separated_values = list(separated_axis.lines[0].get_ydata())
        self.assertEqual(separated_values[:3], values[:3])
        self.assertTrue(math.isnan(separated_values[3]))
        self.assertEqual(separated_values[4:], values[3:])
        self.assertEqual(separated_axis.lines[0].get_label(), "FLOW")

        connected_axis = Figure().subplots()
        PlotDialog._draw_series(
            dialog,
            connected_axis,
            tag,
            separated_times,
            separated_values,
            color="#1F77B4",
            linewidth=1.5,
            marker=None,
            linestyle="-",
            connect_discontinuities=True,
        )

        self.assertEqual(len(connected_axis.lines), 1)
        self.assertEqual(list(connected_axis.lines[0].get_xdata()), times)

    def test_interactive_plot_selection_is_bounded_and_readable(self) -> None:
        tags = tuple(
            TagIdentity(
                f"TAG-{index}",
                "S",
                "M",
                units=f"unit-{index % (MAX_PLOT_UNITS + 1)}",
            )
            for index in range(MAX_PLOT_VARIABLES + 10)
        )

        selected, omitted = limit_plot_tags(tags)

        self.assertLessEqual(len(selected), MAX_PLOT_VARIABLES)
        self.assertLessEqual(len(group_tags_by_unit(selected)), MAX_PLOT_UNITS)
        self.assertEqual(len(selected) + omitted, len(tags))

    def test_excel_preview_splits_more_than_two_units_into_more_charts(self) -> None:
        tags = (
            TagIdentity("FLOW", "S", "M", units="lb/h"),
            TagIdentity("TEMP", "S", "M", units="degF"),
            TagIdentity("PRESSURE", "S", "M", units="psig"),
        )

        groups = excel_chart_groups(
            tags,
            ExcelPlotOptions(layout=EXCEL_LAYOUT_PAIRED),
        )

        self.assertEqual(len(groups), 2)
        self.assertEqual(groups[0].primary_unit, "lb/h")
        self.assertEqual(groups[0].secondary_unit, "degF")
        self.assertEqual(groups[1].primary_unit, "psig")
        self.assertIsNone(groups[1].secondary_unit)

    def test_excel_titles_use_units_without_a_default_brand_prefix(self) -> None:
        tags = (
            TagIdentity("FLOW", "S", "M", units="lb/h"),
            TagIdentity("TEMP", "S", "M", units="degF"),
        )

        default_group = excel_chart_groups(tags, ExcelPlotOptions())[0]
        custom_group = excel_chart_groups(
            tags,
            ExcelPlotOptions(title_prefix="Unit 142"),
        )[0]

        self.assertEqual(default_group.title, "lb/h vs degF")
        self.assertEqual(custom_group.title, "Unit 142: lb/h vs degF")

    def test_excel_unit_priority_controls_primary_and_secondary_axes(self) -> None:
        tags = (
            TagIdentity("FLOW", "S", "M", units="lb/h"),
            TagIdentity("TEMP", "S", "M", units="degF"),
            TagIdentity("PRESSURE", "S", "M", units="psig"),
        )

        groups = excel_chart_groups(
            tags,
            ExcelPlotOptions(
                layout=EXCEL_LAYOUT_PAIRED,
                primary_unit="psig",
                secondary_unit="lb/h",
            ),
        )

        self.assertEqual(groups[0].primary_unit, "psig")
        self.assertEqual(groups[0].secondary_unit, "lb/h")

    def test_excel_indexed_overlay_keeps_unlike_units_on_one_scale(self) -> None:
        tags = (
            TagIdentity("FLOW", "S", "M", units="lb/h"),
            TagIdentity("TEMP", "S", "M", units="degF"),
            TagIdentity("PRESSURE", "S", "M", units="psig"),
        )

        groups = excel_chart_groups(
            tags,
            ExcelPlotOptions(layout=EXCEL_LAYOUT_INDEXED),
        )

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].primary_tags, tags)
        self.assertEqual(
            groups[0].primary_unit,
            "Index (first visible value = 100)",
        )

    def test_fractional_x_axis_range_maps_to_inclusive_rows(self) -> None:
        self.assertEqual(fraction_index_range(10, 0.25, 0.75), (2, 7))

    def test_x_axis_fraction_uses_requested_dates_not_observed_row_dates(self) -> None:
        requested_start = datetime(2026, 7, 1)
        requested_end = datetime(2026, 7, 3)
        observed = {
            ("S", "M", "FLOW"): (
                [datetime(2026, 7, 1, 12), datetime(2026, 7, 2, 12)],
                [1.0, 2.0],
            )
        }

        bounds = _time_bounds(
            observed,
            0.25,
            0.75,
            requested_start,
            requested_end,
        )

        self.assertEqual(
            bounds,
            (datetime(2026, 7, 1, 12), datetime(2026, 7, 2, 12)),
        )

    def test_retired_combined_mode_maps_to_two_axis_panels(self) -> None:
        self.assertEqual(normalized_chart_mode("combined"), CHART_MODE_PAIRED)

    def test_indexed_overlay_preserves_relative_changes(self) -> None:
        indexed, baseline = indexed_values((20.0, 30.0, 10.0))

        self.assertEqual(baseline, 20.0)
        self.assertEqual(indexed, [100.0, 150.0, 50.0])

    def test_accessible_palette_and_line_patterns_are_deterministic(self) -> None:
        self.assertEqual(palette_colors("Colorblind")[0], "#0072B2")
        self.assertEqual(
            [line_style(index, True) for index in range(4)],
            ["-", "--", "-.", ":"],
        )


if __name__ == "__main__":
    unittest.main()
