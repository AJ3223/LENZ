from __future__ import annotations

import unittest
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from lenz.app import (
    CONDITION_MATCH_LABELS,
    EventInputDialog,
    LENZApp,
    _formula_preview_rows,
    load_source_data,
    parse_datetime,
    recent_time_range,
)
from lenz.config import MAX_CONDITIONS
from lenz.event_study.app import EventStudyApp
from lenz.live_ip21 import LiveIP21Unavailable
from lenz.models import (
    CONDITION_MATCH_ANY,
    Condition,
    QueryRequest,
    QuerySummary,
    TagIdentity,
)
from lenz.session_config import SessionConfig
from lenz.formulas import (
    PLOT_STYLE_POINTS,
    FormulaDefinition,
    FormulaVariable,
    SeriesStyle,
)
from lenz.imports import build_manual_import
from lenz.tag_analysis.analysis import PreprocessCondition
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


class AppInputTests(unittest.TestCase):
    def test_calculated_values_button_reports_equation_count(self) -> None:
        button = MagicMock()
        app = SimpleNamespace(formulas=[object(), object()], formula_button=button)

        LENZApp._refresh_formula_button(app)

        button.configure.assert_called_once_with(
            text="Calculated values… (2)"
        )
        button.reset_mock()
        app.formulas = []

        LENZApp._refresh_formula_button(app)

        button.configure.assert_called_once_with(text="Calculated values…")

    def test_configured_u_value_is_added_to_general_plot_data(self) -> None:
        u_identity = TagIdentity(
            "HX-1 U",
            "LENZ",
            "U_VALUE",
            units="Btu/hr-ft²-°F",
            source_kind="u_value",
        )
        timestamp = datetime(2026, 7, 1, 12)
        u_row = (
            timestamp,
            u_identity.tag,
            72.5,
            u_identity.units,
            "HX-1",
            "Configured U",
            u_identity.server,
            u_identity.map_name,
            timestamp,
        )
        with patch("lenz.app.threading.Thread"):
            app = LENZApp()
            app.withdraw()
            _cancel_callbacks(app)
        try:
            app.u_value_equipment_ids = ["HX-1"]
            request = QueryRequest((), (), timestamp, timestamp + timedelta(hours=1))
            summary = QuerySummary(0, 0)

            with patch(
                "lenz.app.configured_u_identities",
                return_value=(u_identity,),
            ):
                app._query_complete((request, summary, (), (), (u_row,)))

            self.assertEqual(app.calculated_rows, (u_row,))
            self.assertIn(u_identity, app.plot_tags)
        finally:
            app._on_close()

    def test_formula_preview_aligns_full_sources_before_downsampling(self) -> None:
        first = TagIdentity("A", "S", "M", numeric=True)
        second = TagIdentity("B", "S", "M", numeric=True)
        definition = FormulaDefinition(
            "sum-id",
            "A plus B",
            "a + b",
            "unit",
            (
                FormulaVariable("a", first),
                FormulaVariable("b", second),
            ),
        )
        start = datetime(2026, 7, 1)
        rows = []
        expected: dict[datetime, float] = {}
        for index in range(400):
            timestamp = start + timedelta(minutes=index)
            first_value = float(index if index % 2 else -index)
            second_value = float((index * 7) % 31)
            expected[timestamp] = first_value + second_value
            for identity, value in (
                (first, first_value),
                (second, second_value),
            ):
                rows.append(
                    (
                        timestamp,
                        identity.tag,
                        value,
                        "",
                        "",
                        "",
                        identity.server,
                        identity.map_name,
                        timestamp,
                    )
                )

        class Cursor:
            def __init__(self) -> None:
                self.rows = list(rows)

            def fetchmany(self, size):
                batch, self.rows = self.rows[:size], self.rows[size:]
                return batch

        class Stream:
            def __enter__(self):
                self.cursor = Cursor()
                return self.cursor

            def __exit__(self, *_args):
                return False

        class Repository:
            def stream(self, received):
                self.received = received
                return Stream()

        request = QueryRequest(
            (first, second),
            (),
            start,
            start + timedelta(minutes=399),
        )
        repository = Repository()
        with patch("lenz.app.MAX_CHART_POINTS_PER_SERIES", 100):
            calculated = _formula_preview_rows(
                repository,
                request,
                (definition,),
                (),
                source_result_rows=len(rows),
            )

        self.assertIs(repository.received, request)
        self.assertGreater(len(calculated), 80)
        self.assertLessEqual(len(calculated), 100)
        self.assertEqual(calculated[0][0], start)
        self.assertEqual(calculated[-1][0], start + timedelta(minutes=399))
        for row in calculated:
            self.assertEqual(row[2], expected[row[0]])

    def test_formula_preview_limit_includes_configured_u_rows(self) -> None:
        u_identity = TagIdentity(
            "Configured U: HX-1",
            "LENZ",
            "U_VALUE",
            source_kind="u-value",
        )
        formula = FormulaDefinition(
            "formula-id",
            "Scaled U",
            "u * 2",
            "",
            (FormulaVariable("u", u_identity),),
        )
        start = datetime(2026, 1, 1)
        rows = tuple(
            (
                start + timedelta(minutes=index),
                u_identity.tag,
                float(index),
                "",
                "",
                "",
                u_identity.server,
                u_identity.map_name,
            )
            for index in range(2)
        )
        request = QueryRequest((), (), start, start + timedelta(minutes=1))

        with (
            patch("lenz.app.MAX_FORMULA_INPUT_VALUES", 1),
            self.assertRaisesRegex(ValueError, "2 source values"),
        ):
            _formula_preview_rows(
                SimpleNamespace(),
                request,
                (formula,),
                rows,
                source_result_rows=0,
            )

    def test_explore_preprocess_filters_preview_chart_and_export_rows(self) -> None:
        output = TagIdentity("OUTPUT", "S", "M", numeric=True)
        trigger = TagIdentity("TRIGGER", "S", "M", numeric=True)
        start = datetime(2026, 7, 1, 12)
        end = start + timedelta(minutes=10)

        def row(timestamp, identity, value):
            return (
                timestamp,
                identity.tag,
                value,
                "",
                "",
                "",
                identity.server,
                identity.map_name,
                timestamp,
            )

        output_rows = (
            row(start, output, 1.0),
            row(start + timedelta(minutes=5), output, 2.0),
            row(end, output, 3.0),
        )
        trigger_rows = (row(start + timedelta(minutes=3), trigger, 1.0),)

        class Cursor:
            def __init__(self, rows):
                self.rows = list(rows)

            def fetchmany(self, size):
                batch, self.rows = self.rows[:size], self.rows[size:]
                return batch

        class Stream:
            def __init__(self, rows):
                self.rows = rows

            def __enter__(self):
                return Cursor(self.rows)

            def __exit__(self, *_args):
                return False

        class Repository:
            is_live = False
            source = SimpleNamespace(label="Fixture snapshot")

            def __init__(self):
                self.preload_requests = []
                self.stream_requests = []

            def _validate(self, _request):
                return None

            def begin_operation(self):
                pass

            def preload(self, request, *, progress_callback=None):
                self.preload_requests.append(request)

            def summarize(self, _request):
                return QuerySummary(3, 3)

            def stream(self, request):
                self.stream_requests.append(request)
                keys = {identity.key for identity in request.selected_tags}
                return Stream(trigger_rows if trigger.key in keys else output_rows)

        request = QueryRequest(
            (output,),
            (),
            start,
            end,
            sample_seconds=60,
        )
        repository = Repository()
        app = LENZApp.__new__(LENZApp)
        app.repository = repository
        app.selected_tags = [output]
        app.u_value_equipment_ids = []
        app.formulas = []
        app.preprocess_conditions = [
            PreprocessCondition(
                Condition(trigger, ">", 0.0),
                timedelta(minutes=5),
            )
        ]
        app._request = MagicMock(return_value=request)
        app._background = MagicMock()
        app._post_background_status = MagicMock()

        app._run_query()
        result = app._background.call_args.args[1]()

        expected = (output_rows[1],)
        self.assertEqual(result[1], QuerySummary(1, 1))
        self.assertEqual(result[2], expected)
        self.assertEqual(result[3], expected)
        self.assertEqual(result[7], expected)
        self.assertEqual(len(repository.preload_requests), 1)
        self.assertEqual(
            repository.preload_requests[0].start,
            start - timedelta(minutes=5),
        )
        self.assertEqual(len(repository.stream_requests), 2)

        app._busy = False
        app.last_request = request
        app.last_summary = result[1]
        app.plot_window = None
        app.u_value_rows = ()
        app.preprocessed_rows = result[7]
        app.excel_plot_tags = (output,)
        app.excel_plot_options = SimpleNamespace(layout="separate")
        app.series_styles = {}
        app._background.reset_mock()
        with (
            patch(
                "lenz.app.filedialog.asksaveasfilename",
                return_value="filtered.xlsx",
            ),
            patch("lenz.app.export_to_excel", return_value=1) as export,
        ):
            app._export()
            app._background.call_args.args[1]()

        self.assertEqual(export.call_args.kwargs["base_rows"], expected)

    def test_saved_configuration_defaults_to_protected_none(self) -> None:
        saved_path = Path("demo-trim-cooler.json")
        with (
            patch(
                "lenz.app.list_session_configs",
                return_value={"demo trim cooler": saved_path},
            ),
            patch("lenz.app.threading.Thread"),
        ):
            app = LENZApp()
            app.withdraw()
            _cancel_callbacks(app)
        try:
            self.assertEqual(
                app.saved_config_combo.cget("values"),
                (NO_SAVED_CONFIG_LABEL, "demo trim cooler"),
            )
            self.assertEqual(
                app.saved_config_var.get(),
                NO_SAVED_CONFIG_LABEL,
            )
            self.assertEqual(str(app.saved_config_combo.cget("state")), "readonly")
            for button in (
                app.load_config_button,
                app.update_config_button,
            ):
                self.assertEqual(str(button.cget("state")), "disabled")
            self.assertEqual(app.manage_config_button.cget("text"), "View all…")
            self.assertEqual(
                str(app.manage_config_button.cget("state")),
                "normal",
            )

            app.saved_config_var.set("demo trim cooler")
            app._saved_config_selection_changed()
            self.assertEqual(
                app._selected_config_path(),
                saved_path,
            )
            self.assertEqual(
                str(app.update_config_button.cget("state")),
                "normal",
            )

            app.active_config_path = saved_path
            app.saved_config_var.set(NO_SAVED_CONFIG_LABEL)
            app._saved_config_selection_changed()
            self.assertIsNone(app.active_config_path)
            self.assertIsNone(app._selected_config_path())
            self.assertEqual(
                str(app.update_config_button.cget("state")),
                "disabled",
            )

            with (
                patch(
                    "lenz.app.simpledialog.askstring",
                    return_value=NO_SAVED_CONFIG_LABEL,
                ),
                patch(
                    "lenz.app.messagebox.showerror"
                ) as showerror,
                patch(
                    "lenz.app.save_session_config"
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

    def test_saved_configuration_manager_lists_loads_and_deletes(self) -> None:
        identity = TagIdentity(
            "TEST-TAG",
            "TEST-SERVER",
            "TEST-MAP",
            description="Test tag",
            units="degF",
        )
        alpha_path = MagicMock(spec=Path)
        beta_path = MagicMock(spec=Path)
        available = {"Alpha": alpha_path, "Beta": beta_path}
        sessions = {
            alpha_path: SessionConfig(
                name="Alpha",
                source_label="Test source",
                start_text="2026-01-01 00:00:00",
                end_text="2026-01-02 00:00:00",
                selected_tags=(identity,),
                conditions=(Condition(identity, ">", 1.0),),
                imports=(),
            ),
            beta_path: SessionConfig(
                name="Beta",
                source_label="Test source",
                start_text="2026-02-01 00:00:00",
                end_text="2026-02-02 00:00:00",
                selected_tags=(),
                conditions=(),
                imports=(),
            ),
        }
        beta_path.unlink.side_effect = lambda: available.pop("Beta")

        with (
            patch(
                "lenz.app.list_session_configs",
                side_effect=lambda _directory: dict(available),
            ),
            patch(
                "lenz.app.load_session_config",
                side_effect=lambda path: sessions[path],
            ),
            patch("lenz.app.threading.Thread"),
        ):
            app = LENZApp()
            app.withdraw()
            _cancel_callbacks(app)
            try:
                app._open_saved_config_manager()
                manager = app.saved_config_manager
                self.assertIsNotNone(manager)
                assert manager is not None
                manager.update_idletasks()
                rows = {
                    manager.tree.item(item, "values")[0]: item
                    for item in manager.tree.get_children()
                }
                self.assertEqual(set(rows), {"Alpha", "Beta"})
                alpha_values = manager.tree.item(rows["Alpha"], "values")
                self.assertEqual(alpha_values[1], "Test source")
                self.assertEqual(alpha_values[3], "1")
                self.assertEqual(alpha_values[5], "1")

                manager.tree.selection_set(rows["Alpha"])
                manager._selection_changed()
                with patch.object(
                    app,
                    "_load_saved_config",
                    return_value=True,
                ) as load_config:
                    manager._load_selected()
                load_config.assert_called_once_with()
                self.assertEqual(app.saved_config_var.get(), "Alpha")
                self.assertIsNone(app.saved_config_manager)

                app._open_saved_config_manager()
                manager = app.saved_config_manager
                self.assertIsNotNone(manager)
                assert manager is not None
                beta_item = next(
                    item
                    for item in manager.tree.get_children()
                    if manager.tree.item(item, "values")[0] == "Beta"
                )
                manager.tree.selection_set(beta_item)
                manager._selection_changed()
                with patch(
                    "lenz.app.messagebox.askyesno",
                    return_value=True,
                ):
                    manager._delete_selected()
                beta_path.unlink.assert_called_once_with()
                self.assertEqual(len(manager.tree.get_children()), 1)
                manager._close()
            finally:
                app.update_idletasks()
                _cancel_callbacks(app)
                app.destroy()

    def test_saved_configuration_case_variants_remap_conditions_formulas_and_styles(
        self,
    ) -> None:
        saved = TagIdentity(
            "TEST-TIC-006",
            "TESTHISTORIAN",
            "UNIQ_ANALOGPVMAP",
            description="Saved metadata",
        )
        current = TagIdentity(
            "TEST-TIC-006",
            "TestHistorian",
            "UNIQ_ANALOGPVMAP",
            description="Current metadata",
        )
        definition = FormulaDefinition(
            formula_id="alias-test",
            name="Controller value",
            expression="PV",
            units="degF",
            variables=(FormulaVariable("PV", saved),),
        )
        with patch("lenz.app.threading.Thread"):
            app = LENZApp()
            app.withdraw()
            _cancel_callbacks(app)
        try:
            app.tags = [current]
            app._pending_session = SessionConfig(
                name="Alias test",
                source_label=app.source_var.get(),
                start_text="2026-01-01 00:00:00",
                end_text="2026-01-02 00:00:00",
                selected_tags=(saved,),
                conditions=(Condition(saved, ">", 1.0),),
                imports=(),
                formulas=(definition,),
                plot_styles=(SeriesStyle(saved, PLOT_STYLE_POINTS),),
                condition_match_mode=CONDITION_MATCH_ANY,
            )
            app._pending_session_path = Path("alias-test.json")

            with patch("lenz.app.messagebox.showwarning") as showwarning:
                app._apply_pending_session()

            showwarning.assert_not_called()
            self.assertEqual(app.selected_tags, [current])
            self.assertEqual(app.conditions[0].identity, current)
            self.assertEqual(
                app.condition_match_mode_var.get(),
                CONDITION_MATCH_LABELS[CONDITION_MATCH_ANY],
            )
            self.assertEqual(app.formulas[0].variables[0].identity, current)
            self.assertEqual(
                app.series_styles[current.key],
                PLOT_STYLE_POINTS,
            )
        finally:
            app.update_idletasks()
            _cancel_callbacks(app)
            app.destroy()

    def test_saved_equipment_selector_defaults_to_protected_none(self) -> None:
        with (
            patch(
                "lenz.event_study.app.available_studies",
                return_value=[],
            ),
            patch("lenz.event_study.app.threading.Thread"),
        ):
            app = EventStudyApp()
            app.withdraw()
            _cancel_callbacks(app)
        try:
            self.assertEqual(
                app.study_combo.cget("values"),
                (NO_SAVED_CONFIG_LABEL,),
            )
            self.assertEqual(app.study_var.get(), NO_SAVED_CONFIG_LABEL)
            self.assertEqual(str(app.study_combo.cget("state")), "readonly")
            self.assertEqual(
                str(app.reload_study_button.cget("state")),
                "disabled",
            )
            app._source_loaded((None, None, 0), [])
            self.assertIn(
                "No saved configuration selected",
                app.study_summary_var.get(),
            )
            self.assertNotIn("Loading", app.study_summary_var.get())
        finally:
            app.update_idletasks()
            _cancel_callbacks(app)
            app.destroy()

    def test_date_only_uses_the_requested_day_boundary(self) -> None:
        self.assertEqual(
            parse_datetime("2026-07-01"),
            datetime(2026, 7, 1),
        )
        self.assertEqual(
            parse_datetime("2026-07-01", end_of_day=True),
            datetime.combine(datetime(2026, 7, 1).date(), time.max),
        )

    def test_timezone_offsets_are_rejected_for_plant_local_inputs(self) -> None:
        with self.assertRaisesRegex(ValueError, "without a timezone offset"):
            parse_datetime("2026-07-01T00:00:00-05:00")

    def test_recent_time_range_is_minute_aligned(self) -> None:
        start, end = recent_time_range(
            timedelta(hours=8),
            now=datetime(2026, 7, 28, 14, 37, 42, 123456),
        )

        self.assertEqual(end, datetime(2026, 7, 28, 14, 37))
        self.assertEqual(start, datetime(2026, 7, 28, 6, 37))

    def test_recent_time_range_rejects_nonpositive_duration(self) -> None:
        with self.assertRaisesRegex(ValueError, "positive"):
            recent_time_range(timedelta(0))

    def test_live_source_load_preserves_catalog_and_reports_failed_value_probe(self) -> None:
        tag = TagIdentity("FLOW", "TestHistorian", "IP_ANALOGMAP")
        repository = SimpleNamespace(
            is_live=True,
            coverage=lambda: (datetime(2026, 7, 27), datetime(2026, 7, 28), 0),
            list_tags=lambda: [tag],
        )
        with patch(
            "lenz.live_ip21.ensure_live_connection",
            side_effect=LiveIP21Unavailable("driver unavailable"),
        ):
            coverage, tags, warning = load_source_data(repository)

        self.assertEqual(coverage[2], 0)
        self.assertEqual(tags, [tag])
        self.assertEqual(warning, "driver unavailable")

    def test_snapshot_source_load_does_not_probe_live_history(self) -> None:
        repository = SimpleNamespace(
            is_live=False,
            coverage=lambda: (datetime(2026, 7, 27), datetime(2026, 7, 28), 12),
            list_tags=lambda: [],
        )
        with patch("lenz.live_ip21.validate_history_connection") as validate:
            _coverage, _tags, warning = load_source_data(repository)

        validate.assert_not_called()
        self.assertIsNone(warning)

    def test_add_condition_accepts_multiple_u_value_style_rows(self) -> None:
        identity = TagIdentity("FLOW", "TestHistorian", "IP_ANALOGMAP")
        conditions = (
            Condition(identity, ">=", 50.0),
            Condition(identity, "<=", 80.0),
        )
        app = LENZApp.__new__(LENZApp)
        app.conditions = []
        app.preprocess_conditions = []
        app.tags = [identity]
        app.selected_tags = [identity]
        app.wait_window = MagicMock()
        app._refresh_conditions = MagicMock()
        app._invalidate_results = MagicMock()

        with patch(
            "lenz.app.ConditionDialog",
            return_value=SimpleNamespace(result=conditions),
        ) as dialog:
            app._add_condition()

        self.assertEqual(app.conditions, list(conditions))
        self.assertEqual(
            dialog.call_args.kwargs["max_conditions"],
            MAX_CONDITIONS,
        )
        self.assertEqual(
            dialog.call_args.kwargs["preferred_tags"],
            (identity,),
        )
        app._refresh_conditions.assert_called_once_with()
        app._invalidate_results.assert_called_once_with()

    def test_clear_selected_tags_resets_selection_and_results(self) -> None:
        app = LENZApp.__new__(LENZApp)
        app.selected_tags = [TagIdentity("FLOW", "S", "M")]
        app._refresh_selected = MagicMock()
        app._refresh_available = MagicMock()
        app._invalidate_results = MagicMock()
        app.status_var = MagicMock()

        app._clear_selected_tags()

        self.assertEqual(app.selected_tags, [])
        app._refresh_selected.assert_called_once_with()
        app._refresh_available.assert_called_once_with()
        app._invalidate_results.assert_called_once_with()

    def test_explore_has_preprocess_and_event_inputs_without_navigation(self) -> None:
        with patch("lenz.app.threading.Thread"):
            app = LENZApp()
            app.withdraw()
            _cancel_callbacks(app)
        try:
            self.assertFalse(hasattr(app, "event_analysis_nav_button"))
            self.assertFalse(hasattr(app, "analyze_selection_button"))
            self.assertTrue(app.add_preprocess_condition_button.winfo_manager())
            self.assertEqual(app.condition_match_mode_var.get(), "All (AND)")
            app.condition_match_mode_combo.set("Any (OR)")
            app.condition_match_mode_combo.event_generate("<<ComboboxSelected>>")
            app.update()
            self.assertEqual(app._condition_match_mode(), CONDITION_MATCH_ANY)
            self.assertTrue(app.event_entry_button.winfo_manager())
            trigger = TagIdentity("TRIGGER", "S", "M", numeric=True)
            condition = Condition(trigger, ">", 0.0)
            app.tags = [trigger]
            app.selected_tags = [trigger]
            event = build_manual_import(
                [("2026-06-01 12:00:00", "Cleaning", "Event")],
                name="Cleaning event",
            )
            with (
                patch.object(app, "wait_window"),
                patch(
                    "lenz.app.ConditionDialog",
                    return_value=SimpleNamespace(result=[condition]),
                ) as condition_dialog,
                patch.object(app, "_ask_preprocess_lookback", return_value=30),
            ):
                app.add_preprocess_condition_button.invoke()
            self.assertEqual(
                app.preprocess_conditions,
                [PreprocessCondition(condition, timedelta(minutes=30))],
            )
            self.assertEqual(
                condition_dialog.call_args.kwargs["preferred_tags"],
                (trigger,),
            )
            with (
                patch.object(app, "wait_window"),
                patch(
                    "lenz.app.EventInputDialog",
                    return_value=SimpleNamespace(result=event),
                ),
            ):
                app.event_entry_button.invoke()
            self.assertIn(event, app.imports)
        finally:
            app.update_idletasks()
            _cancel_callbacks(app)
            app.destroy()

    def test_add_event_puts_a_timestamp_marker_in_imports(self) -> None:
        event = build_manual_import(
            [("2026-06-01 12:00:00", "Cleaning", "Event")],
            name="Cleaning event",
        )
        app = LENZApp.__new__(LENZApp)
        app.wait_window = MagicMock()
        app._import_loaded = MagicMock()
        with patch(
            "lenz.app.EventInputDialog",
            return_value=SimpleNamespace(result=event),
        ):
            app._add_event()
        app._import_loaded.assert_called_once_with(event)
        self.assertFalse(event.tags[0].numeric)

    def test_event_input_stays_a_text_marker_for_numeric_details(self) -> None:
        with patch("lenz.app.threading.Thread"):
            app = LENZApp()
            app.withdraw()
            _cancel_callbacks(app)
        try:
            dialog = EventInputDialog(app)
            dialog.withdraw()
            dialog.label_var.set("Batch 31")
            dialog.time_var.set("2026-06-01 12:00:00")
            dialog.details_var.set("31")
            dialog._accept()

            self.assertIsNotNone(dialog.result)
            self.assertEqual(dialog.result.kind, "event")
            self.assertEqual(dialog.result.tags[0].tag, "Event: Batch 31")
            self.assertFalse(dialog.result.tags[0].numeric)
            self.assertEqual(dialog.result.rows[0].value_text, "31")
        finally:
            app.update_idletasks()
            _cancel_callbacks(app)
            app.destroy()

    def test_clear_imports_removes_only_import_backed_state(self) -> None:
        imported = TagIdentity(
            "Imported: Lab A",
            "Imported",
            "Data",
            import_id="import-1",
        )
        live = TagIdentity("FLOW", "S", "M")
        app = LENZApp.__new__(LENZApp)
        app.imports = [SimpleNamespace(import_id="import-1")]
        app.selected_tags = [imported, live]
        app.conditions = [
            Condition(imported, ">", 1),
            Condition(live, ">", 2),
        ]
        app.preprocess_conditions = [
            PreprocessCondition(
                Condition(imported, ">", 3),
                timedelta(minutes=5),
            ),
            PreprocessCondition(
                Condition(live, ">", 4),
                timedelta(minutes=5),
            ),
        ]
        app.repository = SimpleNamespace(set_imports=MagicMock())
        app._refresh_imports = MagicMock()
        app._refresh_combined_tags = MagicMock()
        app._refresh_selected = MagicMock()
        app._refresh_conditions = MagicMock()
        app._invalidate_results = MagicMock()
        app.status_var = MagicMock()

        with patch("lenz.app.messagebox.askyesno", return_value=True):
            app._clear_imports()

        self.assertEqual(app.imports, [])
        self.assertEqual(app.selected_tags, [live])
        self.assertEqual(app.conditions, [Condition(live, ">", 2)])
        self.assertEqual(
            app.preprocess_conditions,
            [
                PreprocessCondition(
                    Condition(live, ">", 4),
                    timedelta(minutes=5),
                )
            ],
        )
        app.repository.set_imports.assert_called_once_with([])
        app._invalidate_results.assert_called_once_with()

    def test_import_file_accepts_multiple_files_in_one_selection(self) -> None:
        first = Path("quality.csv")
        second = Path("maintenance.xlsx")
        first_item = SimpleNamespace(name=first.name)
        second_item = SimpleNamespace(name=second.name)
        app = LENZApp.__new__(LENZApp)
        app.imports = []
        app._background = MagicMock()
        app.wait_window = MagicMock()
        selections = [
            SimpleNamespace(
                kind="quality",
                timestamp_column="Date",
                included_columns=("Value",),
                aliases={"Value": "Value"},
                units={"Value": ""},
            ),
            SimpleNamespace(
                kind="maintenance",
                timestamp_column="Timestamp",
                included_columns=("Reading",),
                aliases={"Reading": "Reading"},
                units={"Reading": ""},
            ),
        ]

        with (
            patch(
                "lenz.app.filedialog.askopenfilenames",
                return_value=(str(first), str(second)),
            ) as choose,
            patch(
                "lenz.app.review_import",
                side_effect=[SimpleNamespace(), SimpleNamespace()],
            ),
            patch(
                "lenz.app.ImportReviewDialog",
                side_effect=[
                    SimpleNamespace(result=selections[0]),
                    SimpleNamespace(result=selections[1]),
                ],
            ),
            patch(
                "lenz.app.load_transient_import",
                side_effect=[first_item, second_item],
            ) as load,
        ):
            app._import_file()
            message, job, on_success = app._background.call_args.args
            loaded_items = job()

        choose.assert_called_once()
        app._background.assert_called_once()
        self.assertIn("2 data files", message)
        self.assertEqual(loaded_items, (first_item, second_item))
        self.assertEqual(load.call_count, 2)
        self.assertEqual(load.call_args_list[0].args, (first, "quality"))
        self.assertEqual(
            load.call_args_list[0].kwargs["included_columns"],
            ("Value",),
        )
        self.assertEqual(load.call_args_list[1].args, (second, "maintenance"))
        self.assertEqual(on_success.__func__, LENZApp._imports_loaded)

    def test_failed_saved_source_load_preserves_current_session(self) -> None:
        old_import = SimpleNamespace(import_id="old")
        new_import = SimpleNamespace(import_id="new")
        old_repository = SimpleNamespace(
            source=SimpleNamespace(label="Current source"),
            close=MagicMock(),
        )
        candidate = SimpleNamespace(
            is_live=False,
            source=SimpleNamespace(label="New source"),
            set_imports=MagicMock(),
            close=MagicMock(),
        )
        app = LENZApp.__new__(LENZApp)
        app.repository = old_repository
        app.source_var = MagicMock()
        app.source_var.get.return_value = "New source"
        app.source_by_label = {"New source": SimpleNamespace()}
        app.imports = [old_import]
        app._pending_session = SimpleNamespace(imports=(new_import,))
        app._pending_session_path = Path("new.json")
        app._background = MagicMock()
        app._background_error = MagicMock()

        with patch(
            "lenz.app.HistorianRepository",
            return_value=candidate,
        ):
            app._load_source()
        on_error = app._background.call_args.kwargs["on_error"]
        failure = RuntimeError("source unavailable")
        on_error(failure, "trace")

        self.assertIs(app.repository, old_repository)
        self.assertEqual(app.imports, [old_import])
        old_repository.close.assert_not_called()
        candidate.set_imports.assert_called_once_with([new_import])
        candidate.close.assert_called_once_with()
        app.source_var.set.assert_called_once_with("Current source")
        self.assertIsNone(app._pending_session)
        self.assertIsNone(app._pending_session_path)
        app._background_error.assert_called_once_with(failure, "trace")

    def test_source_success_callback_rolls_back_if_ui_apply_fails(self) -> None:
        old_import = SimpleNamespace(import_id="old")
        new_import = SimpleNamespace(import_id="new")
        old_repository = SimpleNamespace(
            source=SimpleNamespace(label="Current source"),
            close=MagicMock(),
        )
        candidate = SimpleNamespace(
            is_live=False,
            source=SimpleNamespace(label="New source"),
            set_imports=MagicMock(),
            close=MagicMock(),
        )
        app = LENZApp.__new__(LENZApp)
        app.repository = old_repository
        app.source_var = MagicMock()
        app.source_var.get.return_value = "New source"
        app.source_by_label = {"New source": SimpleNamespace()}
        app.imports = [old_import]
        app._pending_session = SimpleNamespace(imports=(new_import,))
        app._pending_session_path = Path("new.json")
        app._background = MagicMock()
        app._background_error = MagicMock()
        app._close_plot = MagicMock()
        app._reset_for_loaded_source = MagicMock()
        app._source_loaded = MagicMock(side_effect=RuntimeError("UI apply failed"))

        with patch("lenz.app.HistorianRepository", return_value=candidate):
            app._load_source()
        on_success = app._background.call_args.args[2]
        on_error = app._background.call_args.kwargs["on_error"]

        with self.assertRaisesRegex(RuntimeError, "UI apply failed"):
            on_success((None, [], None))

        self.assertIs(app.repository, old_repository)
        self.assertEqual(app.imports, [old_import])
        old_repository.close.assert_not_called()
        candidate.close.assert_not_called()

        failure = RuntimeError("UI apply failed")
        on_error(failure, "trace")
        candidate.close.assert_called_once_with()
        app._background_error.assert_called_once_with(failure, "trace")

    def test_successful_source_commit_survives_previous_repository_cleanup_failure(self) -> None:
        old_import = SimpleNamespace(import_id="old")
        new_import = SimpleNamespace(import_id="new")
        old_repository = SimpleNamespace(
            source=SimpleNamespace(label="Current source"),
            close=MagicMock(side_effect=RuntimeError("old close failed")),
        )
        candidate = SimpleNamespace(
            is_live=False,
            source=SimpleNamespace(label="New source"),
            set_imports=MagicMock(),
            close=MagicMock(),
        )
        app = LENZApp.__new__(LENZApp)
        app.repository = old_repository
        app.source_var = MagicMock()
        app.source_var.get.return_value = "New source"
        app.source_by_label = {"New source": SimpleNamespace()}
        app.imports = [old_import]
        app._pending_session = SimpleNamespace(imports=(new_import,))
        app._pending_session_path = Path("new.json")
        app._background = MagicMock()
        app._background_error = MagicMock()
        app._close_plot = MagicMock()
        app._reset_for_loaded_source = MagicMock()
        app._source_loaded = MagicMock()

        with patch("lenz.app.HistorianRepository", return_value=candidate):
            app._load_source()
        on_success = app._background.call_args.args[2]

        on_success((None, [], None))

        self.assertIs(app.repository, candidate)
        self.assertEqual(app.imports, [new_import])
        old_repository.close.assert_called_once_with()
        candidate.close.assert_not_called()
        app._background_error.assert_not_called()

    def test_source_failure_is_reported_when_candidate_cleanup_also_fails(self) -> None:
        old_repository = SimpleNamespace(
            source=SimpleNamespace(label="Current source"),
            close=MagicMock(),
        )
        candidate = SimpleNamespace(
            is_live=False,
            source=SimpleNamespace(label="New source"),
            set_imports=MagicMock(),
            close=MagicMock(side_effect=RuntimeError("candidate close failed")),
        )
        app = LENZApp.__new__(LENZApp)
        app.repository = old_repository
        app.source_var = MagicMock()
        app.source_var.get.return_value = "New source"
        app.source_by_label = {"New source": SimpleNamespace()}
        app.imports = []
        app._pending_session = None
        app._pending_session_path = None
        app._background = MagicMock()
        app._background_error = MagicMock()

        with patch("lenz.app.HistorianRepository", return_value=candidate):
            app._load_source()
        on_error = app._background.call_args.kwargs["on_error"]
        failure = RuntimeError("source unavailable")

        on_error(failure, "original trace")

        self.assertIs(app.repository, old_repository)
        app.source_var.set.assert_called_once_with("Current source")
        app._background_error.assert_called_once_with(failure, "original trace")

    def test_background_reports_success_callback_failures(self) -> None:
        class ImmediateThread:
            def __init__(self, *, target, daemon):
                self.target = target

            def start(self):
                self.target()

        app = LENZApp.__new__(LENZApp)
        app._set_busy = MagicMock()
        app._background_error = MagicMock()
        app.after = MagicMock(side_effect=lambda _delay, callback: callback())

        with patch("lenz.app.threading.Thread", ImmediateThread):
            app._background(
                "Working",
                lambda: 42,
                lambda _result: (_ for _ in ()).throw(
                    RuntimeError("render failed")
                ),
            )

        app._set_busy.assert_called_once_with(True, "Working")
        error = app._background_error.call_args.args[0]
        details = app._background_error.call_args.args[1]
        self.assertEqual(str(error), "render failed")
        self.assertIn("RuntimeError: render failed", details)

    def test_export_ignores_a_reentrant_request_while_busy(self) -> None:
        app = LENZApp.__new__(LENZApp)
        app._busy = True
        app.last_request = MagicMock()
        app.last_summary = MagicMock()
        app.plot_window = MagicMock()

        with patch("lenz.app.filedialog.asksaveasfilename") as choose:
            app._export()

        choose.assert_not_called()
        app.plot_window.apply_pending_updates.assert_not_called()

    def test_plot_footer_export_does_not_apply_chart_updates_twice(self) -> None:
        app = LENZApp.__new__(LENZApp)
        app._busy = False
        app.last_request = MagicMock()
        app.last_summary = SimpleNamespace(result_rows=0, matching_timestamps=0)
        app.u_value_rows = ()
        app.plot_window = MagicMock()
        app.plot_window.winfo_exists.return_value = True

        with patch(
            "lenz.app.filedialog.asksaveasfilename",
            return_value="",
        ):
            app._export(plot_updates_applied=True)

        app.plot_window.apply_pending_updates.assert_not_called()


if __name__ == "__main__":
    unittest.main()
