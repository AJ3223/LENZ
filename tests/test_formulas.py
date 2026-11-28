from __future__ import annotations

import json
import tkinter as tk
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from lenz.formula_ui import FormulaDialog
from lenz.formulas import (
    FormulaDefinition,
    FormulaVariable,
    HeatCapacity,
    HeatExchangerArea,
    PLOT_STYLE_POINTS,
    calculate_formula_rows,
    evaluate_formula,
    lmtd,
    load_heat_capacities,
    load_heat_exchanger_areas,
    load_saved_equations,
    save_heat_capacities,
    save_heat_exchanger_areas,
    save_saved_equations,
    u_value,
    validate_formula_definitions,
)
from lenz.models import TagIdentity
from lenz.session_config import (
    SESSION_VERSION,
    SessionConfig,
    load_session_config,
    save_session_config,
)


class FormulaTests(unittest.TestCase):
    def setUp(self):
        self.a = TagIdentity("A", "S", "M", units="kg/h")
        self.b = TagIdentity("B", "S", "M", units="kg/h")
        self.definition = FormulaDefinition(
            "ratio01",
            "A divided by B",
            "exp(log(x) - log(y)) + 2^3",
            "ratio",
            (FormulaVariable("x", self.a), FormulaVariable("y", self.b)),
            PLOT_STYLE_POINTS,
        )

    def test_arithmetic_logs_exponentials_and_caret_power(self):
        self.assertAlmostEqual(
            evaluate_formula(self.definition, {"x": 10, "y": 2}),
            13.0,
        )

    def test_u_value_and_lmtd_helpers(self):
        self.assertAlmostEqual(lmtd(20, 20), 20)
        self.assertAlmostEqual(u_value(1000, 10, 20), 5)
        definition = FormulaDefinition(
            "u01",
            "U",
            "u_value(q, area, lmtd(dt1, dt2))",
            "W/m2-K",
            (
                FormulaVariable("q", self.a),
                FormulaVariable("area", self.b),
                FormulaVariable("dt1", self.a),
                FormulaVariable("dt2", self.b),
            ),
        )
        self.assertGreater(
            evaluate_formula(
                definition,
                {"q": 1000, "area": 10, "dt1": 30, "dt2": 20},
            ),
            0,
        )

    def test_formula_rejects_arbitrary_python(self):
        unsafe = FormulaDefinition(
            "bad",
            "Bad",
            "__import__('os').system('whoami')",
            "",
            (),
        )
        with self.assertRaises(ValueError):
            evaluate_formula(unsafe, {})

    def test_rows_are_aligned_by_timestamp(self):
        timestamp = datetime(2026, 7, 1, 12, 0)
        rows = (
            (timestamp, "A", 10, "kg/h", "", "", "S", "M", timestamp),
            (timestamp, "B", 2, "kg/h", "", "", "S", "M", timestamp),
        )
        calculated = calculate_formula_rows((self.definition,), rows)
        self.assertEqual(len(calculated), 1)
        self.assertEqual(calculated[0][1], "A divided by B")
        self.assertAlmostEqual(calculated[0][2], 13)

    def test_formula_dependencies_are_topologically_ordered(self):
        base = FormulaDefinition(
            "base-id",
            "Base result",
            "x * 2",
            "",
            (FormulaVariable("x", self.a),),
        )
        dependent = FormulaDefinition(
            "dependent-id",
            "Dependent result",
            "prior + 1",
            "",
            (FormulaVariable("prior", base.identity),),
        )
        timestamp = datetime(2026, 7, 1, 12)
        rows = ((timestamp, "A", 3, "", "", "", "S", "M", timestamp),)

        ordered = validate_formula_definitions(
            (dependent, base),
            (self.a,),
        )
        calculated = calculate_formula_rows((dependent, base), rows)

        self.assertEqual(ordered, (base, dependent))
        self.assertEqual([row[1] for row in calculated], ["Base result", "Dependent result"])
        self.assertEqual([row[2] for row in calculated], [6.0, 7.0])

    def test_formula_rename_remaps_dependents_by_stable_id(self):
        original = FormulaDefinition(
            "stable-id",
            "Old name",
            "x * 2",
            "kg/h",
            (FormulaVariable("x", self.a),),
        )
        dependent = FormulaDefinition(
            "dependent-id",
            "Dependent",
            "upstream + 1",
            "kg/h",
            (FormulaVariable("upstream", original.identity),),
        )
        renamed = FormulaDefinition(
            "stable-id",
            "New name",
            original.expression,
            original.units,
            original.variables,
        )

        ordered = validate_formula_definitions(
            (dependent, renamed),
            (self.a,),
        )

        self.assertEqual([item.name for item in ordered], ["New name", "Dependent"])
        self.assertEqual(ordered[1].variables[0].identity, renamed.identity)
        rows = ((datetime(2026, 1, 1), "A", 3.0, "kg/h", "", "", "S", "M"),)
        calculated = calculate_formula_rows(ordered, rows)
        self.assertEqual([row[1] for row in calculated], ["New name", "Dependent"])
        self.assertEqual([row[2] for row in calculated], [6.0, 7.0])

    def test_formula_dependencies_reject_self_cycles_and_missing_inputs(self):
        self_stub = FormulaDefinition("self-id", "Self", "x", "", ())
        self_reference = FormulaDefinition(
            "self-id",
            "Self",
            "x",
            "",
            (FormulaVariable("x", self_stub.identity),),
        )
        with self.assertRaisesRegex(ValueError, "cannot use itself"):
            validate_formula_definitions((self_reference,), (self.a,))

        first_stub = FormulaDefinition("first-id", "First", "x", "", ())
        second_stub = FormulaDefinition("second-id", "Second", "x", "", ())
        first = FormulaDefinition(
            "first-id",
            "First",
            "x",
            "",
            (FormulaVariable("x", second_stub.identity),),
        )
        second = FormulaDefinition(
            "second-id",
            "Second",
            "x",
            "",
            (FormulaVariable("x", first_stub.identity),),
        )
        with self.assertRaisesRegex(ValueError, "circular dependency"):
            validate_formula_definitions((first, second), (self.a,))

        with self.assertRaisesRegex(ValueError, "unavailable input 'B'"):
            validate_formula_definitions((self.definition,), (self.a,))

    def test_heat_capacity_library_round_trip(self):
        path = Path(__file__).with_name("_runtime_cp.json")
        try:
            save_heat_capacities(
                [HeatCapacity("Test fluid", 2.5, "kJ/kg-K", "at 50 C")],
                path,
            )
            self.assertEqual(load_heat_capacities(path)[0].name, "Test fluid")
        finally:
            path.unlink(missing_ok=True)

    def test_default_heat_capacities_use_english_engineering_units(self):
        values = load_heat_capacities(Path(__file__).with_name("_missing_cp.json"))
        self.assertTrue(values)
        self.assertTrue(all(item.units == "Btu/lbm-°F" for item in values))
        water = next(item for item in values if item.name.startswith("Water"))
        self.assertAlmostEqual(water.value, 1.0, places=3)

    def test_heat_capacity_library_requires_positive_values(self):
        path = Path(__file__).with_name("_runtime_cp.json")
        try:
            for invalid in (0, -1):
                with self.subTest(value=invalid):
                    with self.assertRaisesRegex(ValueError, "positive finite"):
                        save_heat_capacities(
                            [HeatCapacity("Invalid", invalid)],
                            path,
                        )
        finally:
            path.unlink(missing_ok=True)

    def test_heat_exchanger_area_library_round_trip(self):
        path = Path(__file__).with_name("_runtime_hx_areas.json")
        try:
            save_heat_exchanger_areas(
                [
                    HeatExchangerArea(
                        "TEST-HX-013",
                        1250.5,
                        "Feed/product exchanger",
                        "Mechanical datasheet",
                    )
                ],
                path,
            )
            loaded = load_heat_exchanger_areas(path)
            self.assertEqual(loaded[0].equipment_number, "TEST-HX-013")
            self.assertEqual(loaded[0].area_ft2, 1250.5)
            self.assertEqual(loaded[0].service, "Feed/product exchanger")
        finally:
            path.unlink(missing_ok=True)

    def test_heat_exchanger_area_requires_unique_positive_equipment_entries(self):
        path = Path(__file__).with_name("_runtime_hx_areas.json")
        try:
            with self.assertRaisesRegex(ValueError, "positive"):
                save_heat_exchanger_areas(
                    [HeatExchangerArea("TEST-HX-013", 0)],
                    path,
                )
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                save_heat_exchanger_areas(
                    [
                        HeatExchangerArea("TEST-HX-013", 100),
                        HeatExchangerArea("TEST-HX-013", 200),
                    ],
                    path,
                )
        finally:
            path.unlink(missing_ok=True)

    def test_saved_equation_library_round_trip_preserves_bindings(self):
        path = Path(__file__).with_name("_runtime_saved_equations.json")
        try:
            save_saved_equations([self.definition], path)
            payload = json.loads(path.read_text(encoding="utf-8"))
            loaded = load_saved_equations(path)

            self.assertEqual(payload["format"], "lenz-equation-library")
            self.assertEqual(payload["version"], 1)
            self.assertEqual(loaded, [self.definition])
            self.assertEqual(loaded[0].variables[0].identity, self.a)
        finally:
            path.unlink(missing_ok=True)

    def test_saved_equation_library_honors_isolated_user_config_directory(self):
        directory = Path(__file__).with_name("_runtime_equation_workspace")
        path = directory / "saved_equations.json"
        try:
            with patch.dict(
                "os.environ",
                {"LENZ_USER_CONFIG_DIR": str(directory)},
            ):
                saved_path = save_saved_equations([self.definition])
                loaded = load_saved_equations()

            self.assertEqual(saved_path, path)
            self.assertEqual(loaded, [self.definition])
            self.assertTrue(path.exists())
        finally:
            path.unlink(missing_ok=True)
            directory.rmdir()

    def test_saved_equation_library_requires_unique_names(self):
        path = Path(__file__).with_name("_runtime_saved_equations.json")
        duplicate = FormulaDefinition(
            "another-id",
            self.definition.name.upper(),
            "x + y",
            "ratio",
            self.definition.variables,
        )
        try:
            with self.assertRaisesRegex(ValueError, "Duplicate saved equation name"):
                save_saved_equations([self.definition, duplicate], path)
            self.assertFalse(path.exists())
        finally:
            path.unlink(missing_ok=True)

    def test_saved_equation_library_rejects_unrecognized_files(self):
        path = Path(__file__).with_name("_runtime_saved_equations.json")
        try:
            path.write_text('{"format": "other", "equations": []}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "format is not recognized"):
                load_saved_equations(path)
        finally:
            path.unlink(missing_ok=True)

    def test_formula_editor_can_save_current_equation_to_library(self):
        root = tk.Tk()
        root.withdraw()
        dialog = FormulaDialog(root, [self.a, self.b], [])
        dialog.withdraw()
        try:
            dialog.name_var.set("Mass-flow ratio")
            dialog.units_var.set("ratio")
            dialog.bindings = [
                FormulaVariable("x", self.a),
                FormulaVariable("y", self.b),
            ]
            dialog.expression.insert("1.0", "x / y")
            with (
                patch(
                    "lenz.formula_ui.load_saved_equations",
                    return_value=[],
                ),
                patch("lenz.formula_ui.save_saved_equations") as save,
                patch("lenz.formula_ui.messagebox.showinfo") as info,
                patch("lenz.formula_ui.messagebox.showerror") as error,
            ):
                dialog._save_to_equation_library()

            error.assert_not_called()
            saved = save.call_args.args[0]
            self.assertEqual(saved[0].name, "Mass-flow ratio")
            self.assertEqual(saved[0].expression, "x / y")
            info.assert_called_once()
        finally:
            dialog.destroy()
            root.destroy()

    def test_formula_editor_resolves_saved_equation_case_variants(self):
        root = tk.Tk()
        root.withdraw()
        saved_identity = TagIdentity(
            "TEST-TIC-006",
            "TESTHISTORIAN",
            "IP_AnalogMap",
        )
        current_identity = TagIdentity(
            "TEST-TIC-006",
            "TestHistorian",
            "IP_ANALOGMAP",
        )
        saved = FormulaDefinition(
            "saved-alias",
            "Case-normalized value",
            "PV",
            "degF",
            (FormulaVariable("PV", saved_identity),),
        )
        dialog = FormulaDialog(root, [current_identity], [])
        dialog.withdraw()
        try:
            with (
                patch(
                    "lenz.formula_ui.SavedEquationDialog",
                    return_value=SimpleNamespace(result=saved),
                ),
                patch("lenz.formula_ui._wait_for_modal_child"),
                patch("lenz.formula_ui.messagebox.showerror") as showerror,
            ):
                dialog._load_saved_equation()

            showerror.assert_not_called()
            self.assertEqual(
                dialog.definitions[0].variables[0].identity,
                current_identity,
            )
        finally:
            dialog.destroy()
            root.destroy()

    def test_formula_editor_keeps_saved_formula_selected_for_library(self):
        root = tk.Tk()
        root.withdraw()
        dialog = FormulaDialog(root, [self.a, self.b], [])
        dialog.withdraw()
        try:
            dialog.name_var.set("Mass-flow ratio")
            dialog.units_var.set("ratio")
            dialog.bindings = [
                FormulaVariable("x", self.a),
                FormulaVariable("y", self.b),
            ]
            dialog.expression.insert("1.0", "x / y")
            with patch("lenz.formula_ui.messagebox.showerror") as error:
                dialog._save_formula()

            error.assert_not_called()
            self.assertEqual(dialog.formula_list.curselection(), (0,))
            self.assertEqual(dialog.editing_index, 0)
            self.assertEqual(dialog.name_var.get(), "Mass-flow ratio")
            self.assertEqual(dialog.units_var.get(), "ratio")
            self.assertEqual(dialog.expression.get("1.0", "end").strip(), "x / y")
            self.assertEqual(dialog.bindings[0].identity, self.a)
            saved_formula_id = dialog.definitions[0].formula_id

            with (
                patch(
                    "lenz.formula_ui.load_saved_equations",
                    return_value=[],
                ),
                patch("lenz.formula_ui.save_saved_equations") as save,
                patch("lenz.formula_ui.messagebox.showinfo"),
                patch("lenz.formula_ui.messagebox.showerror") as library_error,
            ):
                dialog._save_to_equation_library()

            library_error.assert_not_called()
            saved = save.call_args.args[0]
            self.assertEqual(saved[0].formula_id, saved_formula_id)
            self.assertEqual(saved[0].name, "Mass-flow ratio")
        finally:
            dialog.destroy()
            root.destroy()

    def test_session_round_trip_includes_formula(self):
        path = Path(__file__).with_name("_runtime_formula_session.json")
        try:
            session = SessionConfig(
                name="Formula session",
                source_label="Test",
                start_text="2026-07-01",
                end_text="2026-07-02",
                selected_tags=(self.a, self.b),
                conditions=(),
                imports=(),
                formulas=(self.definition,),
            )
            save_session_config(path, session)
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["version"], SESSION_VERSION)
            loaded = load_session_config(path)
            self.assertEqual(loaded.formulas[0].expression, self.definition.expression)
            self.assertEqual(loaded.formulas[0].plot_style, PLOT_STYLE_POINTS)
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
