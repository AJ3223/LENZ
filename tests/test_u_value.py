from __future__ import annotations

import json
import math
import os
import tkinter as tk
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from matplotlib.backend_bases import MouseEvent
from matplotlib.dates import date2num

from lenz.app import APP_BASE, ConditionDialog as CommonConditionDialog
from lenz.models import Condition, QueryRequest, TagIdentity
from lenz.u_value.app import (
    ConditionDialog,
    EquipmentChangeConfirmationDialog,
    EquipmentWorkbookImportDialog,
    ImportedEquipmentSetupDialog,
    UValueApp,
    _equipment_change_summary,
    current_saved_u_value_config_dir,
    list_u_value_configs,
    matching_condition_tags,
    parse_u_value_config,
    read_u_value_rows,
    u_value_config_filename,
    u_value_config_payload,
)
from lenz.u_value.audit import EquipmentAuditLog, configuration_changes
from lenz.u_value.calculation import (
    calculate_sample,
    calculate_series,
    glycerine_water_cp,
    saturated_steam_temperature_f_from_psig,
    summarize_duty_reconciliation,
    summarize_samples,
)
from lenz.u_value.series import (
    calculate_configured_u_rows,
    configured_u_identity,
)
from lenz.u_value.series_ui import ConfiguredUValueDialog
from lenz.u_value.workbook_import import (
    ImportIssue,
    SheetImportResult,
    WorkbookImportResult,
)
from lenz.u_value.learning import (
    DATE_PRECISION_DATE_ONLY,
    DATE_PRECISION_EXACT_TIME,
)
from lenz.u_value.catalog import (
    CatalogStore,
    SEED_PATH,
    equipment_readiness,
    load_fluid_profiles,
)


class UValueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.override_path = Path(__file__).with_name("_runtime_u_value_overrides.json")
        self.override_path.unlink(missing_ok=True)
        self.user_config_dir = Path(__file__).with_name("_runtime_u_value_user_config")
        self.user_config_dir.mkdir(exist_ok=True)
        self.environment = patch.dict(
            os.environ,
            {"LENZ_USER_CONFIG_DIR": str(self.user_config_dir)},
        )
        self.environment.start()
        self.profiles = load_fluid_profiles()
        self.equipment = {
            "id": "TEST-HX",
            "area_ft2": 100.0,
            "correction_factor": 1.0,
            "flow_scale_to_lb_per_hr": 1000.0,
            "duty_method": "auto",
            "tags": {
                "hot_flow": {"tag": "HF", "server": "S", "map": "M"},
                "hot_temp_in": {"tag": "HTI", "server": "S", "map": "M"},
                "hot_temp_out": {"tag": "HTO", "server": "S", "map": "M"},
                "cold_flow": {"tag": "CF", "server": "S", "map": "M"},
                "cold_temp_in": {"tag": "CTI", "server": "S", "map": "M"},
                "cold_temp_out": {"tag": "CTO", "server": "S", "map": "M"},
            },
            "hot": {"cp": {"mode": "fixed", "value": 1.0}},
            "cold": {"cp": {"mode": "fixed", "value": 1.0}},
            "normalization": {"enabled": False, "exponent": 0.8},
            "_defaults": {},
        }
        self.readings = {
            "hot_flow": 1.0,
            "hot_temp_in": 200.0,
            "hot_temp_out": 150.0,
            "cold_flow": 1.0,
            "cold_temp_in": 100.0,
            "cold_temp_out": 130.0,
        }

    def tearDown(self) -> None:
        self.override_path.unlink(missing_ok=True)
        self.environment.stop()
        for path in self.user_config_dir.glob("*"):
            path.unlink(missing_ok=True)
        self.user_config_dir.rmdir()

    def test_seed_contains_fictional_exchangers_and_mappings(self):
        store = CatalogStore(SEED_PATH, self.override_path)
        self.assertEqual(
            {item["id"] for item in store.equipment},
            {"DEMO-HX-101", "DEMO-HX-202", "DEMO-HX-303", "DEMO-HX-505"},
        )
        for equipment in store.equipment:
            self.assertEqual(equipment["source"]["format"], "lenz-fictional-fixture")
            for binding in equipment["tags"].values():
                if binding.get("tag"):
                    self.assertEqual(binding["server"], "LENZ-DEMO")
                    self.assertTrue(binding["tag"].startswith(equipment["id"] + "-"))
        cold_flow = store.get("DEMO-HX-505")["cold"]["flow"]
        self.assertEqual(cold_flow["unit"], "gpm")
        self.assertEqual(cold_flow["density_lb_per_gal"], 8.3)

    def test_saved_u_configs_honor_the_isolated_user_config_directory(self):
        self.assertEqual(
            current_saved_u_value_config_dir(),
            self.user_config_dir / "saved_u_value_configs",
        )

    def test_configured_u_series_reuses_the_u_value_calculation(self):
        timestamp = datetime(2026, 7, 1, 12)
        source_rows = tuple(
            (
                timestamp,
                self.equipment["tags"][role]["tag"],
                value,
                "",
                "",
                "",
                self.equipment["tags"][role]["server"],
                self.equipment["tags"][role]["map"],
                timestamp,
            )
            for role, value in self.readings.items()
        )
        catalog = SimpleNamespace(equipment=[self.equipment])

        rows = calculate_configured_u_rows(
            ("TEST-HX",),
            source_rows,
            catalog=catalog,
        )
        expected = calculate_sample(
            self.equipment,
            timestamp,
            self.readings,
            self.profiles,
        )

        self.assertIsNotNone(expected)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0][2], expected.u_value)
        identity = configured_u_identity(self.equipment)
        self.assertEqual((rows[0][6], rows[0][7], rows[0][1]), identity.key)
        self.assertEqual(identity.source_kind, "u_value")

    def test_configured_u_picker_uses_independent_checkboxes(self):
        second = {**self.equipment, "id": "TEST-HX-2"}
        unready = {"id": "TEST-HX-3", "tags": {}}
        catalog = SimpleNamespace(
            equipment=[self.equipment, second, unready]
        )
        root = APP_BASE()
        root.withdraw()
        try:
            with patch(
                "lenz.u_value.series_ui.CatalogStore",
                return_value=catalog,
            ):
                dialog = ConfiguredUValueDialog(
                    root,
                    ("TEST-HX",),
                    maximum_selections=2,
                )
            dialog.withdraw()

            self.assertEqual(dialog.tree.set("0", "selected"), "☑")
            self.assertEqual(dialog.tree.set("1", "selected"), "☐")
            dialog._toggle_iid("1")
            self.assertEqual(dialog._checked_ids, {"TEST-HX", "TEST-HX-2"})
            self.assertEqual(
                dialog.selected_count_var.get(),
                "2 selected (max 2)",
            )

            dialog._clear()
            self.assertFalse(dialog._checked_ids)
            dialog._select_all()
            self.assertEqual(dialog._checked_ids, {"TEST-HX", "TEST-HX-2"})
            self.assertNotIn("TEST-HX-3", dialog._checked_ids)
            dialog._accept()
            self.assertEqual(dialog.result, ["TEST-HX", "TEST-HX-2"])
        finally:
            if "dialog" in locals() and dialog.winfo_exists():
                dialog.destroy()
            root.destroy()

    def test_prefilled_equipment_is_ready_with_one_or_two_duty_sides(self):
        store = CatalogStore(
            seed_path=SEED_PATH,
            override_path=self.override_path,
        )
        statuses = {
            item["id"]: equipment_readiness(item)[0]
            for item in store.equipment
        }
        self.assertTrue(statuses["DEMO-HX-101"].startswith("Ready"))
        self.assertEqual(statuses["DEMO-HX-303"], "Ready (hot side)")
        self.assertEqual(statuses["DEMO-HX-202"], "Ready (cold side)")

    def test_readiness_is_calculated_from_editable_setup(self):
        equipment = dict(self.equipment)
        equipment["clean_u"] = 100.0
        self.assertEqual(equipment_readiness(equipment), ("Ready", ()))

        equipment["area_ft2"] = ""
        status, issues = equipment_readiness(equipment)
        self.assertEqual(status, "Needs setup")
        self.assertIn("heat-transfer area", issues)

        equipment["area_ft2"] = 100.0
        equipment["tags"] = dict(equipment["tags"])
        equipment["tags"]["cold_flow"] = {
            "tag": "",
            "server": "S",
            "map": "M",
        }
        self.assertEqual(
            equipment_readiness(equipment),
            ("Ready (hot side)", ()),
        )

        equipment["tags"]["cold_flow"] = {
            "tag": "CF",
            "server": "S",
            "map": "M",
        }
        equipment["clean_u"] = None
        self.assertEqual(
            equipment_readiness(equipment),
            ("Ready (no clean U)", ()),
        )

        equipment["spec_mtd_correction"] = {
            "enabled": True,
            "spec_mtd_f": None,
        }
        status, issues = equipment_readiness(equipment)
        self.assertEqual(status, "Needs setup")
        self.assertIn("spec-sheet MTD / corrected LMTD", issues)

    def test_glycerine_profile_interpolates_temperature_and_percentage(self):
        profile = self.profiles["glycerine_water_demo"]
        pure = glycerine_water_cp(150.0, 100.0, profile)
        half = glycerine_water_cp(150.0, 50.0, profile)
        self.assertAlmostEqual(pure, (0.63 + 0.70) / 2)
        self.assertAlmostEqual(half, (pure + 1.0) / 2)
        self.assertAlmostEqual(glycerine_water_cp(150.0, 0.0, profile), 1.0)
        with self.assertRaisesRegex(ValueError, "between 0 and 100"):
            glycerine_water_cp(150.0, 101.0, profile)

    def test_sample_calculates_lmtd_duties_u_and_balance(self):
        timestamp = datetime(2026, 7, 1, 12)
        sample = calculate_sample(
            self.equipment,
            timestamp,
            self.readings,
            self.profiles,
        )
        self.assertIsNotNone(sample)
        expected_lmtd = (70.0 - 50.0) / math.log(70.0 / 50.0)
        self.assertAlmostEqual(sample.lmtd, expected_lmtd)
        self.assertAlmostEqual(sample.hot_duty_btu_hr, 50_000.0)
        self.assertAlmostEqual(sample.cold_duty_btu_hr, 30_000.0)
        self.assertAlmostEqual(sample.hot_mass_flow_lb_hr, 1_000.0)
        self.assertAlmostEqual(sample.cold_mass_flow_lb_hr, 1_000.0)
        self.assertAlmostEqual(sample.hot_delta_t_f, 50.0)
        self.assertAlmostEqual(sample.cold_delta_t_f, 30.0)
        self.assertAlmostEqual(
            sample.u_value,
            40_000.0 / (100.0 * expected_lmtd),
        )
        self.assertAlmostEqual(sample.energy_balance_pct, 50.0)

    def test_sample_converts_gpm_to_mass_flow_per_side(self):
        equipment = json.loads(json.dumps(self.equipment))
        equipment["cold"]["flow"] = {
            "unit": "gpm",
            "density_lb_per_gal": 8.0,
        }
        equipment["normalization"] = {
            "enabled": True,
            "exponent": 0.8,
            "reference_hot_flow": 1_000.0,
            "reference_cold_flow": 480.0,
        }

        sample = calculate_sample(
            equipment,
            datetime(2026, 7, 1, 12),
            self.readings,
            self.profiles,
        )

        self.assertIsNotNone(sample)
        self.assertAlmostEqual(sample.hot_mass_flow_lb_hr, 1_000.0)
        self.assertAlmostEqual(sample.cold_mass_flow_lb_hr, 480.0)
        self.assertAlmostEqual(sample.hot_duty_btu_hr, 50_000.0)
        self.assertAlmostEqual(sample.cold_duty_btu_hr, 14_400.0)
        self.assertAlmostEqual(sample.u_value, sample.raw_u_value)

    def test_gpm_side_without_density_is_excluded_from_duty(self):
        equipment = json.loads(json.dumps(self.equipment))
        equipment["cold"]["flow"] = {
            "unit": "gpm",
            "density_lb_per_gal": None,
        }

        sample = calculate_sample(
            equipment,
            datetime(2026, 7, 1, 12),
            self.readings,
            self.profiles,
        )

        self.assertIsNotNone(sample)
        self.assertIsNone(sample.cold_mass_flow_lb_hr)
        self.assertIsNone(sample.cold_duty_btu_hr)
        self.assertAlmostEqual(sample.heat_duty_btu_hr, 50_000.0)
        self.assertIsNone(sample.energy_balance_pct)

    def test_spec_mtd_mode_recalculates_the_correction_for_each_sample(self):
        equipment = json.loads(json.dumps(self.equipment))
        equipment["spec_mtd_correction"] = {
            "enabled": True,
            "spec_mtd_f": 54.6,
        }

        sample = calculate_sample(
            equipment,
            datetime(2026, 7, 1, 12),
            self.readings,
            self.profiles,
        )

        self.assertIsNotNone(sample)
        expected_lmtd = (70.0 - 50.0) / math.log(70.0 / 50.0)
        self.assertAlmostEqual(sample.lmtd, expected_lmtd)
        self.assertAlmostEqual(sample.corrected_lmtd, 54.6)
        self.assertAlmostEqual(
            sample.lmtd_correction_factor,
            54.6 / expected_lmtd,
        )
        self.assertAlmostEqual(sample.u_value, 40_000.0 / (100.0 * 54.6))

    def test_duty_reconciliation_summarizes_each_equation_factor(self):
        first = calculate_sample(
            self.equipment,
            datetime(2026, 7, 1, 12),
            self.readings,
            self.profiles,
        )
        second_readings = dict(self.readings)
        second_readings["hot_flow"] = 2.0
        second_readings["cold_flow"] = 2.0
        second = calculate_sample(
            self.equipment,
            datetime(2026, 7, 1, 13),
            second_readings,
            self.profiles,
        )
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)

        summary = summarize_duty_reconciliation(
            (first, second),
            area_ft2=100.0,
        )

        self.assertEqual(summary.sample_count, 2)
        self.assertAlmostEqual(summary.hot_duty_btu_hr, 75_000.0)
        self.assertAlmostEqual(summary.cold_duty_btu_hr, 45_000.0)
        self.assertAlmostEqual(summary.median_mismatch_pct, 50.0)
        self.assertAlmostEqual(summary.hot_mass_flow_lb_hr, 1_500.0)
        self.assertAlmostEqual(summary.cold_mass_flow_lb_hr, 1_500.0)
        self.assertAlmostEqual(summary.hot_delta_t_f, 50.0)
        self.assertAlmostEqual(summary.cold_delta_t_f, 30.0)
        self.assertAlmostEqual(summary.hot_cp, 1.0)
        self.assertAlmostEqual(summary.cold_cp, 1.0)
        self.assertGreater(summary.hot_side_u, summary.cold_side_u)

    def test_temperature_cross_is_excluded(self):
        readings = dict(self.readings)
        readings["cold_temp_out"] = 210.0
        self.assertIsNone(
            calculate_sample(
                self.equipment,
                datetime(2026, 7, 1, 12),
                readings,
                self.profiles,
            )
        )

    def test_one_complete_side_still_calculates_u(self):
        equipment = json.loads(json.dumps(self.equipment))
        equipment["tags"]["cold_flow"] = {"tag": "", "server": "", "map": ""}
        equipment["cold"]["cp"]["value"] = None
        sample = calculate_sample(
            equipment,
            datetime(2026, 7, 1, 12),
            self.readings,
            self.profiles,
        )
        self.assertIsNotNone(sample)
        self.assertAlmostEqual(sample.heat_duty_btu_hr, 50_000.0)
        self.assertIsNone(sample.cold_duty_btu_hr)
        self.assertIsNone(sample.energy_balance_pct)

    def test_series_aligns_values_by_full_tag_identity_and_timestamp(self):
        timestamp = datetime(2026, 7, 1, 12)
        rows = []
        for role, binding in self.equipment["tags"].items():
            rows.append(
                (
                    timestamp,
                    binding["tag"],
                    self.readings[role],
                    "",
                    "",
                    "",
                    binding["server"],
                    binding["map"],
                    timestamp,
                )
            )
        rows.append(
            (
                timestamp + timedelta(minutes=1),
                "HF",
                1.0,
                "",
                "",
                "",
                "S",
                "M",
                timestamp,
            )
        )
        samples = calculate_series(self.equipment, rows, self.profiles)
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0].timestamp, timestamp)

    def test_series_converts_one_steam_pressure_binding_for_both_hot_temperatures(self):
        equipment = {
            "id": "STEAM-HX",
            "area_ft2": 1.0,
            "correction_factor": 1.0,
            "duty_method": "cold",
            "tags": {
                "hot_temp_in": {
                    "tag": "PIC",
                    "server": "S",
                    "map": "PV",
                    "value_transform": "saturated_steam_f_from_psig",
                },
                "hot_temp_out": {
                    "tag": "PIC",
                    "server": "S",
                    "map": "PV",
                    "value_transform": "saturated_steam_f_from_psig",
                },
                "cold_flow": {"tag": "FLOW", "server": "S", "map": "PV"},
                "cold_temp_in": {"tag": "TIN", "server": "S", "map": "M"},
                "cold_temp_out": {"tag": "TOUT", "server": "S", "map": "PV"},
            },
            "hot": {"cp": {"mode": "fixed", "value": None}},
            "cold": {"cp": {"mode": "fixed", "value": 0.6}},
            "normalization": {"enabled": False, "exponent": 0.8},
            "_defaults": {},
        }
        timestamp = datetime(2026, 7, 1, 12)
        rows = (
            (timestamp, "PIC", 300.0, "", "", "", "S", "PV", timestamp),
            (timestamp, "FLOW", 50_000.0, "", "", "", "S", "PV", timestamp),
            (timestamp, "TIN", 250.0, "", "", "", "S", "M", timestamp),
            (timestamp, "TOUT", 270.0, "", "", "", "S", "PV", timestamp),
        )

        samples = calculate_series(equipment, rows, self.profiles)

        self.assertEqual(len(samples), 1)
        steam_temperature = saturated_steam_temperature_f_from_psig(300.0)
        self.assertAlmostEqual(steam_temperature, 421.6432279, places=5)
        self.assertAlmostEqual(samples[0].hot_delta_t_f, 0.0)
        self.assertAlmostEqual(samples[0].cold_duty_btu_hr, 600_000.0)
        expected_lmtd = (20.0) / math.log(
            (steam_temperature - 250.0) / (steam_temperature - 270.0)
        )
        self.assertAlmostEqual(samples[0].lmtd, expected_lmtd)
        self.assertAlmostEqual(samples[0].u_value, 600_000.0 / expected_lmtd)

    def test_series_skips_invalid_historian_glycerine_points(self):
        equipment = json.loads(json.dumps(self.equipment))
        equipment["tags"]["cold_glycerine_pct"] = {
            "tag": "GLYC",
            "server": "S",
            "map": "M",
        }
        equipment["cold"]["cp"] = {
            "mode": "glycerine_water",
            "profile": "glycerine_water_demo",
            "glycerine_percent_source": "tag",
            "glycerine_percent": None,
            "glycerine_percent_tag_role": "cold_glycerine_pct",
        }
        start = datetime(2026, 7, 1, 12)
        rows = []
        for offset, glycerine_percent in ((0, 50.0), (1, 100.7186)):
            timestamp = start + timedelta(minutes=offset)
            readings = {
                **self.readings,
                "cold_glycerine_pct": glycerine_percent,
            }
            for role, binding in equipment["tags"].items():
                rows.append(
                    (
                        timestamp,
                        binding["tag"],
                        readings[role],
                        "",
                        "",
                        "",
                        binding["server"],
                        binding["map"],
                        timestamp,
                    )
                )

        diagnostics: dict[str, int] = {}
        samples = calculate_series(
            equipment,
            rows,
            self.profiles,
            diagnostics=diagnostics,
        )

        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0].timestamp, start)
        self.assertEqual(
            diagnostics,
            {
                "candidate_timestamps": 2,
                "rejected_glycerine_percent": 1,
            },
        )

    def test_invalid_fixed_glycerine_setting_still_fails(self):
        equipment = json.loads(json.dumps(self.equipment))
        equipment["cold"]["cp"] = {
            "mode": "glycerine_water",
            "profile": "glycerine_water_demo",
            "glycerine_percent_source": "fixed",
            "glycerine_percent": 101.0,
        }
        with self.assertRaisesRegex(ValueError, "between 0 and 100"):
            calculate_sample(
                equipment,
                datetime(2026, 7, 1, 12),
                self.readings,
                self.profiles,
            )

    def test_summary_compares_before_and_after_cleaning(self):
        start = datetime(2026, 7, 1)
        samples = []
        for index, flow in enumerate((0.5, 0.5, 1.0, 1.0)):
            readings = dict(self.readings)
            readings["hot_flow"] = flow
            readings["cold_flow"] = flow
            samples.append(
                calculate_sample(
                    self.equipment,
                    start + timedelta(days=index),
                    readings,
                    self.profiles,
                )
            )
        summary = summarize_samples(
            samples,
            clean_date=start + timedelta(days=2),
            clean_u=10.0,
        )
        self.assertEqual(summary.sample_count, 4)
        self.assertAlmostEqual(summary.improvement_pct, 100.0)
        self.assertIsNotNone(summary.percent_of_clean)

    def test_override_layer_does_not_modify_seed(self):
        store = CatalogStore(SEED_PATH, self.override_path)
        original = store.get("DEMO-HX-101")
        changed = dict(original)
        changed["area_ft2"] = 999.0
        store.save_override(changed)
        self.assertEqual(store.get("DEMO-HX-101")["area_ft2"], 999.0)
        seed = json.loads(SEED_PATH.read_text(encoding="utf-8"))
        seed_item = next(
            item for item in seed["equipment"] if item["id"] == "DEMO-HX-101"
        )
        self.assertEqual(seed_item["area_ft2"], 240.0)
        store.remove_override("DEMO-HX-101")
        self.assertEqual(store.get("DEMO-HX-101")["area_ft2"], 240.0)

    def test_equipment_audit_log_records_field_level_changes(self):
        changes = configuration_changes(
            {
                "area_ft2": 100.0,
                "tags": {
                    "hot_flow": {
                        "tag": "OLD",
                        "server": "S",
                        "map": "M",
                    }
                },
                "_has_override": False,
            },
            {
                "area_ft2": 125.0,
                "tags": {
                    "hot_flow": {
                        "tag": "NEW",
                        "server": "S",
                        "map": "M",
                    }
                },
                "_has_override": True,
            },
        )
        self.assertEqual(
            [change["field"] for change in changes],
            ["area_ft2", "tags.hot_flow.tag"],
        )

        path = self.user_config_dir / "equipment_audit.jsonl"
        audit = EquipmentAuditLog(path)
        audit.append(
            "TEST-HX",
            "Equipment override saved",
            changes,
            details={"reason": "test"},
        )
        records = audit.records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["equipment_id"], "TEST-HX")
        self.assertEqual(records[0]["action"], "Equipment override saved")
        self.assertEqual(records[0]["changes"], list(changes))
        self.assertTrue(records[0]["timestamp"])
        self.assertTrue(records[0]["user"])
        self.assertEqual(len(path.read_text(encoding="utf-8").splitlines()), 1)

    def test_equipment_change_review_lists_every_change(self):
        changes = tuple(
            {
                "field": f"field_{index:02d}",
                "before": f"old-{index}",
                "after": f"new-{index}",
            }
            for index in range(35)
        )
        summary = _equipment_change_summary(changes)

        self.assertEqual(len(summary.splitlines()), 35)
        self.assertIn("Field 34: old-34 → new-34", summary)
        self.assertNotIn("more change", summary.casefold())

        root = APP_BASE()
        root.withdraw()
        dialog = EquipmentChangeConfirmationDialog(
            root,
            title="Confirm equipment changes",
            prompt="Save these changes?",
            changes=changes,
        )
        dialog.withdraw()
        try:
            self.assertIsNotNone(dialog.changes_text)
            dialog.update_idletasks()
            rendered = dialog.changes_text.get("1.0", "end-1c")
            self.assertEqual(len(rendered.splitlines()), 35)
            self.assertIn("Field 34: old-34 → new-34", rendered)
            self.assertEqual(str(dialog.changes_text.cget("state")), "disabled")
            self.assertLess(dialog.changes_text.yview()[1], 1.0)
            dialog.changes_text.yview_moveto(1.0)
            dialog.update_idletasks()
            self.assertAlmostEqual(dialog.changes_text.yview()[1], 1.0)
            dialog._accept()
            self.assertTrue(dialog.result)
        finally:
            if dialog.winfo_exists():
                dialog.destroy()
            root.destroy()

    def test_equipment_change_detection_ignores_hidden_float_precision(self):
        before = {
            "area_ft2": 25756.901043455342,
            "correction_factor": 0.24171169720181612,
            "hot": {"cp": {"value": 1.0000004123}},
        }
        after = {
            "area_ft2": 25756.9,
            "correction_factor": 0.241712,
            "hot": {"cp": {"value": 1.0}},
        }

        self.assertEqual(configuration_changes(before, after), ())
        self.assertEqual(
            configuration_changes(
                before,
                {**after, "correction_factor": 0.241713},
            )[0]["field"],
            "correction_factor",
        )

    def test_catalog_trims_seed_import_and_saved_override_numbers(self):
        seed_path = self.user_config_dir / "precision-seed.json"
        override_path = self.user_config_dir / "precision-overrides.json"
        seed_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "defaults": {"flow_scale_to_lb_per_hr": 1.0000004123},
                    "equipment": [
                        {
                            "id": "TEST-HX-001",
                            "area_ft2": 25756.901043455342,
                            "correction_factor": 0.24171169720181612,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        store = CatalogStore(seed_path=seed_path, override_path=override_path)

        loaded = store.get("TEST-HX-001")
        self.assertEqual(loaded["area_ft2"], 25756.9)
        self.assertEqual(loaded["correction_factor"], 0.241712)
        self.assertEqual(loaded["_defaults"]["flow_scale_to_lb_per_hr"], 1.0)

        loaded["area_ft2"] = 123.4567890123
        store.save_override(loaded)
        persisted = json.loads(override_path.read_text(encoding="utf-8"))
        self.assertEqual(
            persisted["equipment"]["TEST-HX-001"]["area_ft2"],
            123.457,
        )

    def test_equipment_setup_initial_collection_has_no_precision_changes(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                collected = app._collect_configuration()
                original = app.catalog.get(str(collected["id"]))

                self.assertEqual(configuration_changes(original, collected), ())
                with (
                    patch("lenz.u_value.app.messagebox.showinfo") as info,
                    patch.object(app, "_confirm_equipment_changes") as confirm,
                    patch.object(app.catalog, "save_override") as save_override,
                ):
                    app._save_configuration()
                info.assert_called_once()
                confirm.assert_not_called()
                save_override.assert_not_called()
            finally:
                app.destroy()

    def test_removed_equipment_can_be_restored_with_its_override(self):
        store = CatalogStore(SEED_PATH, self.override_path)
        changed = store.get("DEMO-HX-101")
        changed["service"] = "Edited service"
        changed["area_ft2"] = 999.0
        store.save_override(changed)

        self.assertTrue(store.hide_equipment("DEMO-HX-101"))
        with self.assertRaises(KeyError):
            store.get("DEMO-HX-101")
        self.assertIn(
            "DEMO-HX-101",
            {item["id"] for item in store.hidden_equipment},
        )

        reloaded = CatalogStore(SEED_PATH, self.override_path)
        self.assertNotIn(
            "DEMO-HX-101",
            {item["id"] for item in reloaded.equipment},
        )
        self.assertTrue(reloaded.restore_equipment("DEMO-HX-101"))
        restored = reloaded.get("DEMO-HX-101")
        self.assertEqual(restored["service"], "Edited service")
        self.assertEqual(restored["area_ft2"], 999.0)

        seed = json.loads(SEED_PATH.read_text(encoding="utf-8"))
        seed_item = next(
            item for item in seed["equipment"] if item["id"] == "DEMO-HX-101"
        )
        self.assertNotEqual(seed_item["area_ft2"], 999.0)

    def test_analyze_u_uses_export_style_date_controls(self):
        app = UValueApp()
        app.withdraw()
        try:
            original = (app.start_var.get(), app.end_var.get())
            expected_start = datetime(2026, 7, 29, 6, 0)
            expected_end = datetime(2026, 7, 29, 7, 0)
            with patch(
                "lenz.u_value.app.recent_time_range",
                return_value=(expected_start, expected_end),
            ):
                app.last_hour_button.invoke()

            self.assertEqual(app.start_var.get(), "2026-07-29 06:00:00")
            self.assertEqual(app.end_var.get(), "2026-07-29 07:00:00")
            app.undo_time_button.invoke()
            self.assertEqual((app.start_var.get(), app.end_var.get()), original)
            self.assertEqual(app.start_picker_button.cget("text"), "Pick…")
            self.assertEqual(app.end_picker_button.cget("text"), "Pick…")
            self.assertEqual(app.clean_date_picker_button.cget("text"), "Pick…")
        finally:
            app.destroy()

    def test_equipment_setup_edits_service_and_previews_readiness(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                self.assertEqual(
                    str(app.equipment_id_entry.cget("state")),
                    "readonly",
                )
                equipment_id = str(app.current["id"])
                original_area = app.config_vars["area"].get()

                app.config_vars["area"].set("")
                app._refresh_readiness_preview()
                self.assertIn(
                    "Calculated readiness: Needs setup",
                    app.readiness_preview_var.get(),
                )
                self.assertIn(
                    "heat-transfer area",
                    app.readiness_preview_var.get(),
                )

                app.config_vars["area"].set(original_area)
                app.config_vars["service"].set("Editable service")
                self.assertEqual(str(app.provenance_text.cget("state")), "normal")
                app.provenance_text.insert("end", "\nOperator-reviewed area note.")
                with (
                    patch.object(
                        app,
                        "_confirm_equipment_changes",
                        return_value=True,
                    ) as confirmation,
                    patch("lenz.u_value.app.messagebox.showinfo"),
                ):
                    app._save_configuration()
                confirmation.assert_called_once()
                self.assertEqual(app.current["service"], "Editable service")
                self.assertIn(
                    "Operator-reviewed area note.",
                    app.current["setup_notes"],
                )
                self.assertEqual(
                    app.catalog.get(equipment_id)["service"],
                    "Editable service",
                )
                records = app.equipment_audit_log.records()
                self.assertEqual(records[-1]["equipment_id"], equipment_id)
                self.assertEqual(
                    records[-1]["action"],
                    "Equipment override saved",
                )
                self.assertIn(
                    "service",
                    {change["field"] for change in records[-1]["changes"]},
                )
                self.assertIn(
                    "setup_notes",
                    {change["field"] for change in records[-1]["changes"]},
                )
            finally:
                app.destroy()

    def test_equipment_remove_and_restore_controls_are_recoverable(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                equipment_id = str(app.current["id"])
                app.equipment_tree.selection_set(equipment_id)
                with patch.object(
                    app,
                    "_confirm_equipment_changes",
                    return_value=True,
                ):
                    app._remove_equipment()
                self.assertIn(
                    equipment_id,
                    {item["id"] for item in app.catalog.hidden_equipment},
                )
                self.assertNotEqual(str(app.current["id"]), equipment_id)

                with (
                    patch(
                        "lenz.u_value.app.simpledialog.askstring",
                        return_value=equipment_id,
                    ),
                    patch.object(
                        app,
                        "_confirm_equipment_changes",
                        return_value=True,
                    ),
                ):
                    app._restore_equipment()
                self.assertEqual(str(app.current["id"]), equipment_id)
                self.assertNotIn(
                    equipment_id,
                    {item["id"] for item in app.catalog.hidden_equipment},
                )
                self.assertEqual(
                    [
                        record["action"]
                        for record in app.equipment_audit_log.records()[-2:]
                    ],
                    [
                        "Exchanger removed from active list",
                        "Exchanger restored to active list",
                    ],
                )
            finally:
                app.destroy()

    def test_mapping_change_requires_confirmation_and_is_logged(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                equipment_id = str(app.current["id"])
                role = "hot_flow"
                original = str(app.current["tags"][role]["tag"])
                app.tag_tree.selection_set(role)
                app._load_tag_editor()
                app.tag_name_var.set("CONFIRM-TEST-TAG")

                with patch.object(
                    app,
                    "_confirm_equipment_changes",
                    return_value=False,
                ):
                    app._save_tag_editor()
                self.assertEqual(app.current["tags"][role]["tag"], original)

                with patch.object(
                    app,
                    "_confirm_equipment_changes",
                    return_value=True,
                ):
                    app._save_tag_editor()
                self.assertEqual(
                    app.current["tags"][role]["tag"],
                    "CONFIRM-TEST-TAG",
                )
                record = app.equipment_audit_log.records()[-1]
                self.assertEqual(record["equipment_id"], equipment_id)
                self.assertEqual(record["action"], "Mapping draft updated")
                self.assertFalse(record["details"]["persisted"])
            finally:
                app.destroy()

    def test_trends_have_a_dedicated_tab_and_completed_analysis_opens_it(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                self.assertEqual(
                    [
                        app.notebook.tab(tab, "text")
                        for tab in app.notebook.tabs()
                    ],
                    [
                        "Analyze U",
                        "Trends",
                        "Duty Reconciliation",
                        "U Reference Learning",
                        "Equipment Setup",
                    ],
                )
                self.assertEqual(
                    app.import_equipment_button.cget("text"),
                    "Import workbook…",
                )
                self.assertEqual(
                    app.save_import_template_button.cget("text"),
                    "Save workbook template…",
                )
                self.assertIn(
                    "Use the LENZ workbook template for new imports.",
                    app.import_workbook_note.cget("text"),
                )
                self.assertIs(
                    app.canvas.get_tk_widget().master.master,
                    app.trends_page.content,
                )
                self.assertIs(app.metrics_frame.master, app.trends_page.content)
                self.assertEqual(app.metrics_frame.grid_info()["row"], 5)
                self.assertIsNotNone(app.learning_history_canvas.toolbar)
                self.assertIsNotNone(app.learning_history_inspector)
                self.assertEqual(
                    app.apply_learning_button.cget("text"),
                    "Use suggested values",
                )
                self.assertEqual(
                    [
                        app.learning_notebook.tab(tab, "text")
                        for tab in app.learning_notebook.tabs()
                    ],
                    [
                        "Cleaning evidence",
                        "Reference decision",
                    ],
                )
                app._draw_learning_history(
                    (
                        {
                            "applied_at": "2026-07-29 12:00:00",
                            "clean_u": 100.0,
                            "dirty_u": 50.0,
                        },
                    )
                )
                x_limits = app.learning_history_axis.get_xlim()
                self.assertAlmostEqual(x_limits[1] - x_limits[0], 2.0)
                summary = summarize_samples(
                    (),
                    clean_date=None,
                    clean_u=None,
                )
                with patch.object(app, "_draw_plot"):
                    app._run_complete(
                        app.current,
                        (),
                        summary,
                        None,
                    )
                self.assertEqual(
                    app.notebook.select(),
                    str(app.trends_tab),
                )
            finally:
                app.destroy()

    def test_workbook_import_inserts_valid_sheet_and_audits_source(self):
        imported = {**self.equipment, "id": "TEST-HX-015", "service": "Imported HX"}
        sheet_result = SheetImportResult(
            sheet_name="HX TEST-HX-015",
            source_format="template-v1",
            equipment=imported,
        )
        workbook_result = WorkbookImportResult(
            path=Path("C:/incoming/multiple-exchangers.xlsx"),
            sheets=(sheet_result,),
        )
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                fake_dialog = SimpleNamespace(result=(sheet_result,))
                with (
                    patch(
                        "lenz.u_value.app.filedialog.askopenfilename",
                        return_value=str(workbook_result.path),
                    ),
                    patch(
                        "lenz.u_value.app.read_equipment_workbook",
                        return_value=workbook_result,
                    ),
                    patch(
                        "lenz.u_value.app.EquipmentWorkbookImportDialog",
                        return_value=fake_dialog,
                    ),
                    patch.object(app, "wait_window"),
                    patch("lenz.u_value.app.messagebox.showinfo"),
                ):
                    app._import_equipment_workbook()

                saved = app.catalog.get("TEST-HX-015")
                self.assertEqual(saved["service"], "Imported HX")
                self.assertEqual(str(app.current["id"]), "TEST-HX-015")
                audit = app.equipment_audit_log.records()[-1]
                self.assertEqual(audit["action"], "Equipment workbook imported")
                self.assertEqual(audit["details"]["worksheet"], "HX TEST-HX-015")
            finally:
                app.destroy()

    def test_workbook_review_imports_only_the_selected_valid_sheets(self):
        first = SheetImportResult(
            sheet_name="First HX",
            source_format="template-v2",
            equipment={**self.equipment, "id": "TEST-HX-015"},
        )
        second = SheetImportResult(
            sheet_name="Second HX",
            source_format="template-v2",
            equipment={**self.equipment, "id": "TEST-HX-016"},
        )
        invalid = SheetImportResult(
            sheet_name="Invalid HX",
            source_format="template-v2",
            equipment={**self.equipment, "id": "TEST-HX-017"},
            issues=(ImportIssue("error", "Area is required.", "area_ft2"),),
        )
        result = WorkbookImportResult(
            path=Path("C:/incoming/select-sheets.xlsx"),
            sheets=(first, second, invalid),
        )
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            dialog = EquipmentWorkbookImportDialog(
                app,
                result,
                active_ids=(),
                hidden_ids=(),
            )
            dialog.withdraw()
            try:
                self.assertEqual(dialog.tree.set("0", "included"), "Yes")
                self.assertEqual(dialog.tree.set("1", "included"), "Yes")
                self.assertEqual(dialog.tree.set("2", "included"), "—")

                dialog._toggle_iid("0")

                self.assertEqual(dialog.tree.set("0", "included"), "No")
                self.assertEqual(
                    dialog.import_button.cget("text"),
                    "Import 1 selected exchanger(s)",
                )
                fixed_invalid = {
                    **self.equipment,
                    "id": "TEST-HX-017",
                    "service": "Fixed in staged setup",
                }
                fake_editor = SimpleNamespace(result=(fixed_invalid, ()))
                with (
                    patch(
                        "lenz.u_value.app.ImportedEquipmentSetupDialog",
                        return_value=fake_editor,
                    ),
                    patch.object(dialog, "wait_window"),
                ):
                    dialog._edit_iid("2")

                self.assertEqual(dialog.tree.set("2", "included"), "Yes")
                self.assertEqual(
                    dialog.import_button.cget("text"),
                    "Import 2 selected exchanger(s)",
                )
                dialog._accept()
                self.assertEqual(
                    [sheet.equipment_id for sheet in dialog.result],
                    ["TEST-HX-016", "TEST-HX-017"],
                )
            finally:
                try:
                    dialog.destroy()
                except tk.TclError:
                    pass
                app.destroy()

    def test_imported_equipment_setup_preview_edits_staged_values(self):
        imported = {
            **self.equipment,
            "id": "TEST-HX-018",
            "service": "Original service",
        }
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            dialog = ImportedEquipmentSetupDialog(app, imported)
            dialog.withdraw()
            try:
                dialog.general_vars["service"].set("Edited before import")
                dialog.general_vars["area"].set("123.456789")
                dialog.side_edit_vars["cold"]["flow_unit"].set("GPM")
                dialog.side_edit_vars["cold"]["density"].set("8.212345678")

                dialog._accept()

                self.assertIsNotNone(dialog.result)
                equipment, issues = dialog.result
                self.assertFalse(
                    [issue for issue in issues if issue.level == "error"]
                )
                self.assertEqual(equipment["service"], "Edited before import")
                self.assertEqual(equipment["area_ft2"], 123.457)
                self.assertEqual(equipment["cold"]["flow"]["unit"], "gpm")
                self.assertEqual(
                    equipment["cold"]["flow"]["density_lb_per_gal"],
                    8.21235,
                )
            finally:
                try:
                    dialog.destroy()
                except tk.TclError:
                    pass
                app.destroy()

    def test_fictional_cold_side_exchanger_calculates_u(self):
        store = CatalogStore(
            seed_path=SEED_PATH,
            override_path=self.override_path,
        )
        equipment = store.get("DEMO-HX-202")

        sample = calculate_sample(
            equipment,
            datetime(2026, 7, 1, 12),
            {
                "hot_temp_in": 250.0,
                "hot_temp_out": 200.0,
                "cold_flow": 1000.0,
                "cold_temp_in": 100.0,
                "cold_temp_out": 150.0,
            },
            self.profiles,
        )

        self.assertIsNotNone(sample)
        self.assertIsNone(sample.hot_duty_btu_hr)
        self.assertAlmostEqual(sample.cold_duty_btu_hr, 50_000.0)
        self.assertGreater(sample.u_value, 0)

    def test_duty_reconciliation_identifies_higher_calculation_for_chart_window(self):
        first = calculate_sample(
            self.equipment,
            datetime(2026, 7, 1, 12),
            self.readings,
            self.profiles,
        )
        second_readings = dict(self.readings)
        second_readings["hot_flow"] = 3.0
        second = calculate_sample(
            self.equipment,
            datetime(2026, 7, 1, 13),
            second_readings,
            self.profiles,
        )
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        summary = summarize_samples(
            (first, second),
            clean_date=None,
            clean_u=None,
        )
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                app._run_complete(
                    self.equipment,
                    (first, second),
                    summary,
                    None,
                )
                app.u_axis.set_xlim(
                    first.timestamp - timedelta(minutes=5),
                    first.timestamp + timedelta(minutes=5),
                )
                app._update_duty_reconciliation()

                self.assertIn(
                    "Hot-side calculation is higher",
                    app.duty_status_var.get(),
                )
                self.assertIn(
                    "Measurement cause is not determined",
                    app.duty_status_detail_var.get(),
                )
                self.assertEqual(
                    app.duty_bar_value_vars["hot"].get(),
                    "50,000 Btu/hr",
                )
                self.assertEqual(
                    app.duty_bar_value_vars["cold"].get(),
                    "30,000 Btu/hr",
                )
                rows = app.duty_breakdown_tree.get_children()
                self.assertEqual(len(rows), 2)
                self.assertEqual(
                    app.duty_breakdown_tree.item(rows[0], "values")[:5],
                    ("Hot", "1,000", "50.00", "1.0000", "50,000"),
                )
                self.assertNotIn(
                    "U cross-check",
                    [
                        app.notebook.tab(tab, "text")
                        for tab in app.notebook.tabs()
                    ],
                )
            finally:
                app.destroy()

    def test_plot_uses_rolling_average_without_binned_median_guides(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                samples = tuple(
                    SimpleNamespace(
                        timestamp=datetime(2026, 7, 1) + timedelta(minutes=index),
                        u_value=float(50 + index),
                        energy_balance_pct=float(index * 2),
                    )
                    for index in range(8)
                )
                summary = SimpleNamespace(
                    before_median_u=None,
                    after_median_u=None,
                )

                app._draw_plot(app.current, samples, summary, None)

                labels = [
                    line.get_label()
                    for axis in (app.u_axis, app.balance_axis)
                    for line in axis.lines
                ]
                self.assertIn("15-sample rolling average", labels)
                self.assertFalse(
                    any("binned median" in label.casefold() for label in labels)
                )
            finally:
                app.destroy()

    def test_plot_hover_tip_works_after_a_missing_period(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                start = datetime(2026, 7, 1)
                minutes = (0, 1, 2, 60, 61, 62)
                samples = tuple(
                    SimpleNamespace(
                        timestamp=start + timedelta(minutes=minute),
                        u_value=float(50 + index),
                        energy_balance_pct=float(10 + index),
                    )
                    for index, minute in enumerate(minutes)
                )
                summary = SimpleNamespace(
                    before_median_u=None,
                    after_median_u=None,
                )
                app.show_rolling_average_var.set(True)
                app.rolling_average_samples_var.set(3)
                app.connect_discontinuities_var.set(False)

                app._draw_plot(app.current, samples, summary, None)
                app.canvas.draw()

                later_u_raw_line = next(
                    line
                    for line in app.u_axis.lines
                    if line.get_label() == "_nolegend_"
                    and line.get_color() == "#348aa7"
                )
                later_u_average_line = next(
                    line
                    for line in app.u_axis.lines
                    if line.get_label() == "_nolegend_"
                    and line.get_color() == "#0b6275"
                )
                later_balance_raw_line = next(
                    line
                    for line in app.balance_axis.lines
                    if line.get_label() == "_nolegend_"
                    and line.get_color() == "#e76f51"
                )
                later_balance_average_line = next(
                    line
                    for line in app.balance_axis.lines
                    if line.get_label() == "_nolegend_"
                    and line.get_color() == "#9c422a"
                )
                self.assertEqual(later_u_raw_line.get_gid(), "Calculated U raw")
                self.assertEqual(
                    later_u_average_line.get_gid(),
                    "3-sample rolling average",
                )
                self.assertEqual(
                    later_balance_raw_line.get_gid(),
                    "Duty mismatch raw",
                )
                self.assertEqual(
                    later_balance_average_line.get_gid(),
                    "3-sample rolling average",
                )

                point = samples[-1]
                x, y = app.u_axis.transData.transform(
                    (date2num(point.timestamp), 54.0)
                )
                app.value_inspector._on_motion(
                    MouseEvent("motion_notify_event", app.canvas, x, y)
                )

                self.assertIsNotNone(app.value_inspector.annotation)
                self.assertTrue(app.value_inspector.annotation.get_visible())
                self.assertIn(
                    "3-sample rolling average",
                    app.value_inspector.annotation.get_text(),
                )
                self.assertIn("Value: 54", app.value_inspector.annotation.get_text())

                x, y = app.balance_axis.transData.transform(
                    (date2num(point.timestamp), 14.0)
                )
                app.value_inspector._on_motion(
                    MouseEvent("motion_notify_event", app.canvas, x, y)
                )

                self.assertTrue(app.value_inspector.annotation.get_visible())
                self.assertIn(
                    "Value: 14 [Duty mismatch (%)]",
                    app.value_inspector.annotation.get_text(),
                )
            finally:
                app.destroy()

    def test_completed_analysis_reports_rejected_glycerine_points(self):
        sample = calculate_sample(
            self.equipment,
            datetime(2026, 7, 1, 12),
            self.readings,
            self.profiles,
        )
        self.assertIsNotNone(sample)
        summary = summarize_samples(
            (sample,),
            clean_date=None,
            clean_u=None,
        )
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                with patch.object(app, "_draw_plot"):
                    app._run_complete(
                        self.equipment,
                        (sample,),
                        summary,
                        None,
                        rejected_glycerine_percent=1,
                    )
                self.assertEqual(app.last_rejected_glycerine_percent, 1)
                self.assertIn(
                    "1 historian point with glycerine % outside 0–100 was excluded",
                    app.status_var.get(),
                )
                self.assertEqual(app.metric_vars["samples"].get(), "1")
            finally:
                app.destroy()

    def test_failed_analysis_clears_previous_results(self):
        sample = calculate_sample(
            self.equipment,
            datetime(2026, 7, 1, 12),
            self.readings,
            self.profiles,
        )
        self.assertIsNotNone(sample)
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                app.last_samples = (sample,)
                app.last_summary = summarize_samples(
                    (sample,),
                    clean_date=None,
                    clean_u=None,
                )
                app.metric_vars["median"].set("45.28")
                app.export_button.configure(state="normal")
                with (
                    patch.object(app, "_clear_plot"),
                    patch("lenz.u_value.app.messagebox.showerror"),
                ):
                    app._run_failed(RuntimeError("test failure"))
                self.assertEqual(app.last_samples, ())
                self.assertIsNone(app.last_summary)
                self.assertTrue(
                    all(
                        variable.get() == "—"
                        for variable in app.metric_vars.values()
                    )
                )
                self.assertEqual(str(app.export_button.cget("state")), "disabled")
                self.assertEqual(
                    app.status_var.get(),
                    "Analysis failed. Previous results were cleared.",
                )
            finally:
                app.destroy()

    def test_analyze_u_prefills_learning_ranges_from_the_full_window(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                self.assertTrue(
                    all(
                        not variable.get()
                        for variable in app.learning_range_vars.values()
                    )
                )
                item = app._collect_configuration()
                start = datetime(2026, 7, 1)
                cleaning_date = datetime(2026, 7, 8, 12)
                end = datetime(2026, 7, 15)
                samples = (
                    SimpleNamespace(
                        timestamp=datetime(2026, 7, 4),
                        u_value=10.0,
                        energy_balance_pct=5.0,
                    ),
                    SimpleNamespace(
                        timestamp=datetime(2026, 7, 11),
                        u_value=20.0,
                        energy_balance_pct=4.0,
                    ),
                )
                summary = summarize_samples(
                    samples,
                    clean_date=cleaning_date,
                    clean_u=float(item["clean_u"]),
                )
                with patch.object(app, "_draw_plot"):
                    app._run_complete(
                        item,
                        samples,
                        summary,
                        cleaning_date,
                        start,
                        end,
                    )

                self.assertEqual(
                    {
                        key: variable.get()
                        for key, variable in app.learning_range_vars.items()
                    },
                    {
                        "dirty_start": "2026-07-01 00:00:00",
                        "dirty_end": "2026-07-08 12:00:00",
                        "clean_start": "2026-07-08 12:00:00",
                        "clean_end": "2026-07-15 00:00:00",
                    },
                )
                events = app.learning_store.events(str(item["id"]))
                self.assertEqual(len(events), 1)
                self.assertEqual(
                    events[0]["occurred_at"],
                    "2026-07-08 12:00:00",
                )
                self.assertEqual(
                    events[0]["date_precision"],
                    DATE_PRECISION_EXACT_TIME,
                )
                self.assertIn(
                    "Clean U 20.000",
                    app.learning_suggestion_var.get(),
                )
                self.assertIn("Provisional", app.learning_eligibility_var.get())
                self.assertEqual(
                    str(app.apply_learning_button.cget("state")),
                    "disabled",
                )

                with patch.object(app, "_draw_plot"):
                    app._run_complete(
                        item,
                        samples,
                        summary,
                        cleaning_date,
                        start,
                        end,
                    )
                self.assertEqual(
                    len(app.learning_store.events(str(item["id"]))),
                    1,
                )
            finally:
                app.destroy()

    def test_mapping_editor_is_labeled_and_fits_common_window_sizes(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.attributes("-alpha", 0.0)
            app.deiconify()
            try:
                app.notebook.select(app.configure_tab)
                expected_labels = {
                    "role": "Mapping role",
                    "tag": "Aspen tag",
                    "server": "Aspen server",
                    "map": "Aspen map",
                }
                self.assertEqual(
                    {
                        key: widget.cget("text")
                        for key, widget in app.tag_editor_labels.items()
                    },
                    expected_labels,
                )

                for width, height in (
                    (900, 600),
                    (960, 600),
                    (980, 680),
                    (1024, 640),
                    (1024, 768),
                    (1280, 720),
                    (1280, 800),
                    (1366, 768),
                    (1440, 900),
                    (1420, 920),
                    (1536, 864),
                    (1600, 900),
                    (1920, 1080),
                ):
                    with self.subTest(size=f"{width}x{height}"):
                        app.geometry(f"{width}x{height}+0+0")
                        app.notebook.select(app.configure_tab)
                        app.update()
                        frame_right = (
                            app.mapping_frame.winfo_rootx()
                            + app.mapping_frame.winfo_width()
                        )
                        frame_bottom = (
                            app.mapping_frame.winfo_rooty()
                            + app.mapping_frame.winfo_height()
                        )
                        for key, entry in app.tag_editor_entries.items():
                            self.assertGreater(
                                entry.winfo_width(),
                                70 if width < 960 else 100,
                                f"{key} editor is too narrow at {width}x{height}",
                            )
                            self.assertLessEqual(
                                entry.winfo_rootx() + entry.winfo_width(),
                                frame_right,
                            )
                            self.assertLessEqual(
                                entry.winfo_rooty() + entry.winfo_height(),
                                frame_bottom,
                            )
                        self.assertGreater(app.tag_scrollbar.winfo_width(), 100)
                        for widget in (
                            app.view_equipment_audit_button,
                            app.restore_defaults_button,
                            app.save_equipment_button,
                        ):
                            app.configure_page.scroll_to_widget(widget)
                            self.assertTrue(
                                app.configure_page.widget_is_fully_visible(widget),
                                f"Equipment audit control is not reachable at {width}x{height}",
                            )
                        if height <= 640:
                            app.configure_page.scroll_to_widget(
                                app.tag_editor_entries["map"]
                            )
                            self.assertTrue(
                                app.configure_page.widget_is_fully_visible(
                                    app.tag_editor_entries["map"]
                                ),
                                f"Mapping editor is not reachable at {width}x{height}",
                            )
                            app.configure_page.canvas.yview_moveto(0)
                        app.notebook.select(app.analyze_tab)
                        app.update()
                        root_right = app.winfo_rootx() + app.winfo_width()
                        root_bottom = app.winfo_rooty() + app.winfo_height()
                        for button in (
                            app.remove_equipment_button,
                            app.restore_equipment_button,
                        ):
                            self.assertLessEqual(
                                button.winfo_rootx() + button.winfo_width(),
                                root_right,
                            )
                            self.assertLessEqual(
                                button.winfo_rooty() + button.winfo_height(),
                                root_bottom,
                            )
                        for button in (
                            app.undo_time_button,
                            app.add_condition_button,
                            app.edit_condition_button,
                            app.remove_condition_button,
                            app.clear_conditions_button,
                            app.saved_config_combo,
                            app.save_analysis_config_button,
                            app.load_analysis_config_button,
                            app.update_analysis_config_button,
                            app.delete_analysis_config_button,
                            app.run_button,
                            app.export_button,
                        ):
                            app.analyze_page.scroll_to_widget(button)
                            self.assertLessEqual(
                                button.winfo_rootx() + button.winfo_width(),
                                root_right,
                            )
                            self.assertLessEqual(
                                button.winfo_rooty() + button.winfo_height(),
                                root_bottom,
                            )
                        self.assertGreaterEqual(
                            app.run_button.winfo_rooty(),
                            app.analysis_footer.winfo_rooty()
                            + app.analysis_footer.winfo_height(),
                            "Analyze actions must be the final controls on the tab.",
                        )
                        app.notebook.select(app.trends_tab)
                        app.update()
                        self.assertGreater(
                            app.canvas.get_tk_widget().winfo_height(),
                            300 if height <= 640 else 80,
                            f"Analysis chart is too short at {width}x{height}",
                        )
                        for metric_card in app.metrics_frame.winfo_children():
                            app.trends_page.scroll_to_widget(metric_card)
                            self.assertTrue(
                                app.trends_page.widget_is_fully_visible(
                                    metric_card
                                ),
                                f"Trend metric is not reachable at {width}x{height}",
                            )
                        app.notebook.select(app.learning_tab)
                        app.learning_notebook.select(
                            app.learning_evidence_tab
                        )
                        app.update()
                        self.assertGreater(
                            app.learning_event_tree.winfo_width(),
                            200,
                        )
                        for widget in (
                            app.recalculate_learning_button,
                            app.recalculate_all_learning_button,
                        ):
                            app.learning_page.scroll_to_widget(widget)
                            self.assertTrue(
                                app.learning_page.widget_is_fully_visible(widget),
                                f"Learning control is not reachable at {width}x{height}",
                            )
                        app.learning_notebook.select(
                            app.learning_history_tab
                        )
                        app.update()
                        for widget in (
                            app.apply_learning_button,
                            app.learning_history_tree,
                            app.learning_history_canvas.get_tk_widget(),
                            app.learning_history_toolbar,
                        ):
                            app.learning_page.scroll_to_widget(widget)
                            self.assertTrue(
                                app.learning_page.widget_is_fully_visible(widget),
                                f"Learning history is not reachable at {width}x{height}",
                            )
                        self.assertGreater(
                            app.learning_history_canvas.get_tk_widget().winfo_height(),
                            80,
                            f"Learning history chart is too short at {width}x{height}",
                        )
            finally:
                app.destroy()

    def test_setpoint_learning_scrolls_from_any_descendant(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.attributes("-alpha", 0.0)
            app.deiconify()
            try:
                app.geometry("1024x600+0+0")
                app.notebook.select(app.learning_tab)
                app.update()
                app.learning_page.canvas.yview_moveto(0)
                before = app.learning_page.canvas.yview()[0]

                self.assertTrue(app._learning_wheel_bindings)
                app.recalculate_learning_button.event_generate(
                    "<MouseWheel>",
                    delta=-120,
                )
                app.update()

                self.assertGreater(app.learning_page.canvas.yview()[0], before)

                after = app.learning_page.canvas.yview()[0]
                result = app._on_learning_page_mousewheel(
                    SimpleNamespace(
                        widget=app.equipment_tree,
                        delta=-120,
                        num=None,
                    )
                )
                self.assertIsNone(result)
                self.assertEqual(app.learning_page.canvas.yview()[0], after)
            finally:
                app.destroy()

    def test_condition_tag_typeahead_prioritizes_names_and_searches_descriptions(self):
        tags = (
            TagIdentity(
                "PUMP-RUN",
                "TestHistorian",
                "IP_ANALOGMAP",
                description="Feed pump running",
            ),
            TagIdentity(
                "TEST-FI-002",
                "TestHistorian",
                "IP_ANALOGMAP",
                description="Cold flow",
            ),
            TagIdentity(
                "OTHER",
                "TestHistorian",
                "IP_ANALOGMAP",
                description="Pump permissive",
            ),
        )
        self.assertEqual(
            [item.tag for item in matching_condition_tags("pump", tags)],
            ["PUMP-RUN", "OTHER"],
        )
        self.assertEqual(
            [item.tag for item in matching_condition_tags("fi-002", tags)],
            ["TEST-FI-002"],
        )

    def test_condition_dialog_accepts_pasted_or_dropped_tag_identity(self):
        identity = TagIdentity(
            "TEST-FI-002",
            "TestHistorian",
            "IP_ANALOGMAP",
            description="Cold flow",
        )
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            dialog = ConditionDialog(app, (identity,))
            dialog.withdraw()
            try:
                dialog._apply_tag_text(
                    "TEST-FI-002\tTestHistorian\tIP_ANALOGMAP"
                )
                self.assertEqual(dialog.tag_var.get(), identity.tag)
                self.assertEqual(dialog.server_var.get(), identity.server)
                self.assertEqual(dialog.map_var.get(), identity.map_name)

                dialog.tag_var.set("TEST-FI")
                dialog._refresh_suggestions()
                self.assertEqual(dialog.filtered_tags, (identity,))
                self.assertIn(
                    "TEST-FI-002",
                    dialog.tag_combo.cget("values")[0],
                )

                with patch.object(
                    dialog,
                    "clipboard_get",
                    return_value=identity.tag,
                ):
                    dialog.paste_tag_button.invoke()
                self.assertEqual(dialog.tag_var.get(), identity.tag)
            finally:
                if dialog.winfo_exists():
                    dialog.destroy()
                app.destroy()

    def test_condition_dialog_lists_selected_tags_first_without_duplicates(self):
        alphabetical = TagIdentity(
            "TEST-FI-001",
            "TestHistorian",
            "IP_ANALOGMAP",
            description="Alphabetical first tag",
        )
        selected_other_map = TagIdentity(
            "TEST-TI-012",
            "TestHistorian",
            "UNIQ_ANALOGPVMAP",
            description="Selected controller PV",
        )
        selected_default_map = TagIdentity(
            "TEST-FI-011",
            "TestHistorian",
            "IP_ANALOGMAP",
            description="Selected flow",
        )
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            dialog = ConditionDialog(
                app,
                (alphabetical, selected_default_map, selected_other_map),
                preferred_tags=(
                    selected_other_map,
                    selected_default_map,
                    selected_other_map,
                ),
            )
            dialog.withdraw()
            try:
                self.assertEqual(
                    dialog.filtered_tags[:2],
                    (selected_other_map, selected_default_map),
                )
                self.assertEqual(
                    dialog.filtered_tags.count(selected_other_map),
                    1,
                )
                self.assertIn(
                    "2 selected tags shown first",
                    dialog.suggestion_var.get(),
                )
                self.assertIn(
                    selected_other_map.tag,
                    dialog.tag_combo.cget("values")[0],
                )
            finally:
                if dialog.winfo_exists():
                    dialog.destroy()
                app.destroy()

    def test_condition_dialog_refreshes_matches_after_server_or_map_edit(self):
        identity = TagIdentity(
            "TEST-TIC-007",
            "TestHistorian",
            "UNIQ_ANALOGPVMAP",
            description="Temperature controller PV",
        )
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            dialog = ConditionDialog(app, (identity,))
            dialog.withdraw()
            try:
                dialog.tag_var.set(identity.tag)
                dialog._refresh_suggestions()
                self.assertEqual(dialog.filtered_tags, ())
                self.assertEqual(dialog.suggestion_var.get(), "0 matching tags")

                dialog.server_var.set(identity.server)
                dialog.map_var.set(identity.map_name)
                self.assertEqual(dialog.filtered_tags, (identity,))
                self.assertEqual(dialog.suggestion_var.get(), "1 matching tag")
                self.assertIn(
                    identity.display,
                    dialog.tag_combo.cget("values")[0],
                )
                self.assertEqual(
                    dialog._identity_from_text(identity.tag),
                    identity,
                )

                dialog.server_var.set("OtherServer")
                self.assertEqual(dialog.filtered_tags, ())
                dialog.server_var.set(identity.server)
                self.assertEqual(dialog.filtered_tags, (identity,))
            finally:
                if dialog.winfo_exists():
                    dialog.destroy()
                app.destroy()

    def test_configured_condition_tags_include_local_historian_catalog(self):
        identity = TagIdentity(
            "TEST-TIC-007",
            "TestHistorian",
            "UNIQ_ANALOGPVMAP",
            description="Temperature controller PV",
        )
        source = SimpleNamespace(kind="duckdb")
        repository = MagicMock()
        repository.list_tags.return_value = [identity]
        app = object.__new__(UValueApp)
        app.catalog = SimpleNamespace(equipment=())

        with (
            patch.dict(
                "lenz.u_value.app.SOURCES",
                {"live": source},
            ),
            patch(
                "lenz.u_value.app.HistorianRepository",
                return_value=repository,
            ) as repository_class,
        ):
            matches = app._configured_condition_tags()

        self.assertEqual(matches, (identity,))
        repository_class.assert_called_once_with(source)
        repository.list_tags.assert_called_once_with()
        repository.close.assert_called_once_with()

    def test_condition_dialog_dropdown_stays_open_without_stealing_focus(self):
        tags = (
            TagIdentity(
                "TEST-POINT-201",
                "TestHistorian",
                "UNIQ_DISCPVMAP",
            ),
            TagIdentity(
                "TEST-POINT-201-BACKUP",
                "TestHistorian",
                "UNIQ_DISCPVMAP",
            ),
        )
        root = APP_BASE()
        root.geometry("420x160+40+40")
        dialog = None
        try:
            dialog = ConditionDialog(root, tags)
            root.update()
            dialog.server_var.set("TestHistorian")
            dialog.map_var.set("UNIQ_DISCPVMAP")
            dialog.tag_var.set("201")
            dialog.tag_combo.focus_force()
            dialog.tag_combo.icursor("end")
            caret_before = dialog.tag_combo.index("insert")

            dialog._on_tag_typing(SimpleNamespace(keysym="7"))
            root.update()

            self.assertTrue(dialog._suggestion_popup_is_open())
            self.assertEqual(dialog.focus_get(), dialog.tag_combo)
            self.assertEqual(dialog.tag_var.get(), "201")
            self.assertEqual(
                dialog.tag_combo.index("insert"),
                caret_before,
            )
            self.assertEqual(len(dialog.filtered_tags), 2)
            list_selection = dialog.tk.splitlist(
                dialog.tk.call(
                    dialog._suggestion_listbox,
                    "curselection",
                )
            )
            self.assertEqual(list_selection, ())

            dialog._suggestion_down()
            self.assertEqual(dialog.tag_var.get(), "201")
            self.assertEqual(dialog.focus_get(), dialog.tag_combo)
            self.assertEqual(
                dialog._accept_keyboard_suggestion(),
                "break",
            )
            self.assertEqual(dialog.tag_var.get(), tags[0].tag)
            self.assertFalse(dialog._suggestion_popup_is_open())
        finally:
            if dialog is not None and dialog.winfo_exists():
                dialog.destroy()
            root.destroy()

    def test_common_condition_entry_uses_u_value_dialog(self):
        identity = TagIdentity(
            "TEST-FI-002",
            "TestHistorian",
            "IP_ANALOGMAP",
        )
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            dialog = CommonConditionDialog(app, (identity,))
            dialog.withdraw()
            try:
                self.assertIsInstance(dialog, ConditionDialog)
                self.assertEqual(dialog.title(), "Add run condition")
                self.assertTrue(dialog.paste_tag_button.winfo_exists())
                self.assertTrue(dialog.add_condition_row_button.winfo_exists())
            finally:
                if dialog.winfo_exists():
                    dialog.destroy()
                app.destroy()

    def test_condition_dialog_adds_multiple_conditions_for_one_tag(self):
        identity = TagIdentity(
            "TEST-FI-002",
            "TestHistorian",
            "IP_ANALOGMAP",
        )
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            dialog = ConditionDialog(app, (identity,), initial=identity)
            dialog.withdraw()
            try:
                dialog.operator_var.set(">=")
                dialog.value_var.set("50")
                dialog.add_condition_row_button.invoke()
                self.assertEqual(len(dialog.condition_rows), 2)
                second_operator, second_value, _row = dialog.condition_rows[1]
                second_operator.set("<=")
                second_value.set("80")

                dialog._accept()

                self.assertEqual(
                    dialog.result,
                    (
                        Condition(identity, ">=", 50.0),
                        Condition(identity, "<=", 80.0),
                    ),
                )
            finally:
                if dialog.winfo_exists():
                    dialog.destroy()
                app.destroy()

    def test_u_value_config_round_trip_keeps_exchanger_dates_and_conditions(self):
        conditions = (
            Condition(
                TagIdentity("TEST-FI-002", "TestHistorian", "IP_ANALOGMAP"),
                ">=",
                50.0,
            ),
            Condition(
                TagIdentity("TEST-FI-002", "TestHistorian", "IP_ANALOGMAP"),
                "<=",
                80.0,
            ),
        )
        payload = u_value_config_payload(
            "DEMO-HX-101",
            "2026-07-01 00:00",
            "2026-07-14 23:59",
            "2026-07-08 12:00",
            conditions,
            sample_seconds=90,
        )
        self.assertEqual(payload["sample_seconds"], 90)
        self.assertEqual(
            parse_u_value_config(payload),
            (
                "DEMO-HX-101",
                "2026-07-01 00:00",
                "2026-07-14 23:59",
                "2026-07-08 12:00",
                conditions,
            ),
        )
        legacy = dict(payload)
        legacy["version"] = 1
        legacy.pop("learning", None)
        legacy.pop("sample_seconds", None)
        self.assertEqual(parse_u_value_config(legacy)[0], "DEMO-HX-101")

    def test_u_value_config_listing_is_scoped_to_one_exchanger(self):
        first_path = self.user_config_dir / "legacy-first.json"
        second_path = self.user_config_dir / "legacy-second.json"
        first_path.write_text(
            json.dumps(
                u_value_config_payload(
                    "HX-A",
                    "2026-07-01 00:00",
                    "2026-07-02 00:00",
                    "",
                    (),
                    name="Standard",
                )
            ),
            encoding="utf-8",
        )
        second_path.write_text(
            json.dumps(
                u_value_config_payload(
                    "HX-B",
                    "2026-07-03 00:00",
                    "2026-07-04 00:00",
                    "",
                    (),
                    name="Standard",
                )
            ),
            encoding="utf-8",
        )

        self.assertEqual(
            list_u_value_configs(self.user_config_dir, equipment_id="hx-a"),
            {"Standard": first_path},
        )
        self.assertEqual(
            list_u_value_configs(self.user_config_dir, equipment_id="HX-B"),
            {"Standard": second_path},
        )
        self.assertNotEqual(
            u_value_config_filename("HX-A", "Standard"),
            u_value_config_filename("HX-B", "Standard"),
        )

    def test_equipment_selection_refreshes_only_its_saved_configs(self):
        with (
            patch("lenz.u_value.app.threading.Thread"),
            patch(
                "lenz.u_value.app.SAVED_U_VALUE_CONFIG_DIR",
                self.user_config_dir,
            ),
        ):
            app = UValueApp()
            app.withdraw()
            try:
                first_id = str(app.current["id"])
                second_id = next(
                    str(item["id"])
                    for item in app.catalog.equipment
                    if str(item["id"]) != first_id
                )
                first_path = self.user_config_dir / u_value_config_filename(
                    first_id,
                    "Standard",
                )
                second_path = self.user_config_dir / u_value_config_filename(
                    second_id,
                    "Standard",
                )
                first_path.write_text(
                    json.dumps(
                        u_value_config_payload(
                            first_id,
                            "2026-07-01 00:00",
                            "2026-07-02 00:00",
                            "",
                            (),
                            name="Standard",
                        )
                    ),
                    encoding="utf-8",
                )
                second_path.write_text(
                    json.dumps(
                        u_value_config_payload(
                            second_id,
                            "2026-07-03 00:00",
                            "2026-07-04 00:00",
                            "",
                            (),
                            name="Standard",
                        )
                    ),
                    encoding="utf-8",
                )

                app._refresh_analysis_configs()
                self.assertEqual(app.saved_config_paths, {"Standard": first_path})
                app.saved_config_var.set("Standard")
                app.active_config_path = first_path

                app.equipment_tree.selection_set(second_id)
                app.equipment_tree.focus(second_id)
                app._equipment_selected()

                self.assertEqual(app.saved_config_paths, {"Standard": second_path})
                self.assertEqual(app.saved_config_var.get(), "<none>")
                self.assertIsNone(app.active_config_path)
            finally:
                app.destroy()

    def test_date_only_cleaning_excludes_the_whole_day_from_u_evidence(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                item = app._collect_configuration()
                start = datetime(2025, 1, 20)
                cleaning_date = datetime(2025, 1, 24)
                end = datetime(2025, 1, 28)
                samples = (
                    SimpleNamespace(
                        timestamp=datetime(2025, 1, 22),
                        u_value=10.0,
                        energy_balance_pct=5.0,
                    ),
                    SimpleNamespace(
                        timestamp=datetime(2025, 1, 24, 12),
                        u_value=999.0,
                        energy_balance_pct=99.0,
                    ),
                    SimpleNamespace(
                        timestamp=datetime(2025, 1, 26),
                        u_value=20.0,
                        energy_balance_pct=4.0,
                    ),
                )
                summary = summarize_samples(
                    samples,
                    clean_date=cleaning_date,
                    clean_u=float(item["clean_u"]),
                )
                with patch.object(app, "_draw_plot"):
                    app._run_complete(
                        item,
                        samples,
                        summary,
                        cleaning_date,
                        start,
                        end,
                        clean_date_precision=DATE_PRECISION_DATE_ONLY,
                    )

                self.assertEqual(
                    {
                        key: variable.get()
                        for key, variable in app.learning_range_vars.items()
                    },
                    {
                        "dirty_start": "2025-01-20 00:00:00",
                        "dirty_end": "2025-01-23 23:59:59",
                        "clean_start": "2025-01-25 00:00:00",
                        "clean_end": "2025-01-28 00:00:00",
                    },
                )
                equipment_id = str(item["id"])
                event = app.learning_store.events(equipment_id)[0]
                self.assertEqual(
                    event["date_precision"],
                    DATE_PRECISION_DATE_ONLY,
                )
                profile = app.learning_store.profile(equipment_id, ())
                evidence = profile["event_evidence"][event["event_id"]]
                self.assertEqual(evidence["dirty_stats"]["count"], 1)
                self.assertEqual(evidence["dirty_stats"]["median"], 10.0)
                self.assertEqual(evidence["clean_stats"]["count"], 1)
                self.assertEqual(evidence["clean_stats"]["median"], 20.0)
                self.assertIn("Provisional", app.learning_eligibility_var.get())
            finally:
                app.destroy()

    def test_conditions_can_be_removed_and_edited_individually(self):
        first = Condition(
            TagIdentity("TAG-A", "TestHistorian", "IP_ANALOGMAP"),
            ">=",
            10.0,
        )
        second = Condition(
            TagIdentity("TAG-B", "TestHistorian", "IP_ANALOGMAP"),
            "<=",
            20.0,
        )
        replacement = Condition(first.identity, ">=", 15.0)
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                app.conditions = [first, second]
                app._refresh_conditions(selected_index=0)
                fake_dialog = SimpleNamespace(result=(replacement,))
                with (
                    patch(
                        "lenz.u_value.app.ConditionDialog",
                        return_value=fake_dialog,
                    ),
                    patch.object(app, "wait_window"),
                ):
                    app._edit_condition()
                self.assertEqual(app.conditions, [replacement, second])

                app.condition_tree.selection_set("1")
                app._remove_condition()
                self.assertEqual(app.conditions, [replacement])
                self.assertEqual(len(app.condition_tree.get_children()), 1)
            finally:
                app.destroy()

    def test_save_and_load_analysis_config_restores_current_exchanger(self):
        config_name = "_runtime_u_value_config"
        condition = Condition(
            TagIdentity("TAG-A", "TestHistorian", "IP_ANALOGMAP"),
            ">=",
            10.0,
        )
        with (
            patch("lenz.u_value.app.threading.Thread"),
            patch(
                "lenz.u_value.app.SAVED_U_VALUE_CONFIG_DIR",
                self.user_config_dir,
            ),
        ):
            app = UValueApp()
            app.withdraw()
            try:
                expected_equipment = str(app.current["id"])
                path = self.user_config_dir / u_value_config_filename(
                    expected_equipment,
                    config_name,
                )
                app.start_var.set("2026-07-01 00:00")
                app.end_var.set("2026-07-14 23:59")
                app.clean_date_var.set("2026-07-08 12:00")
                app.conditions = [condition]
                with patch(
                    "lenz.u_value.app.simpledialog.askstring",
                    return_value=config_name,
                ):
                    app._save_analysis_config()

                self.assertTrue(path.exists())
                self.assertEqual(app.saved_config_var.get(), config_name)
                self.assertIn(config_name, app.saved_config_combo["values"])
                app.start_var.set("2025-01-01")
                app.end_var.set("2025-01-02")
                app.clean_date_var.set("")
                app.conditions = []
                app._refresh_conditions()
                app._load_analysis_config()

                self.assertEqual(app.current["id"], expected_equipment)
                self.assertEqual(app.start_var.get(), "2026-07-01 00:00")
                self.assertEqual(app.end_var.get(), "2026-07-14 23:59")
                self.assertEqual(app.clean_date_var.get(), "2026-07-08 12:00")
                self.assertEqual(app.conditions, [condition])

                app.start_var.set("2026-07-02 00:00")
                app._update_analysis_config()
                app.start_var.set("2025-01-01")
                app._load_analysis_config()
                self.assertEqual(app.start_var.get(), "2026-07-02 00:00")

                with patch(
                    "lenz.u_value.app.messagebox.askyesno",
                    return_value=True,
                ):
                    app._delete_analysis_config()
                self.assertFalse(path.exists())
                self.assertEqual(app.saved_config_var.get(), "<none>")
            finally:
                app.destroy()

    def test_trend_visibility_expands_the_remaining_chart(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                app.show_balance_chart_var.set(False)
                app._trend_visibility_changed("balance")
                self.assertTrue(app.u_axis.get_visible())
                self.assertFalse(app.balance_axis.get_visible())
                self.assertEqual(
                    (
                        app.u_axis.get_subplotspec().rowspan.start,
                        app.u_axis.get_subplotspec().rowspan.stop,
                    ),
                    (0, 2),
                )
                self.assertEqual(app.u_axis.get_xlabel(), "Plant time")

                app.show_balance_chart_var.set(True)
                app.show_u_chart_var.set(False)
                app._trend_visibility_changed("u")
                self.assertFalse(app.u_axis.get_visible())
                self.assertTrue(app.balance_axis.get_visible())
                self.assertEqual(
                    (
                        app.balance_axis.get_subplotspec().rowspan.start,
                        app.balance_axis.get_subplotspec().rowspan.stop,
                    ),
                    (0, 2),
                )
                self.assertEqual(
                    app.balance_axis.get_title(),
                    app._trend_chart_title,
                )

                app.show_balance_chart_var.set(False)
                app._trend_visibility_changed("balance")
                self.assertTrue(app.show_u_chart_var.get())
                self.assertTrue(app.u_axis.get_visible())
                self.assertFalse(app.balance_axis.get_visible())
            finally:
                app.destroy()

    def test_chart_legend_toggle_controls_all_u_value_charts(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                samples = tuple(
                    SimpleNamespace(
                        timestamp=datetime(2026, 7, 1) + timedelta(minutes=index),
                        u_value=float(50 + index),
                        energy_balance_pct=float(10 + index),
                    )
                    for index in range(2)
                )
                summary = SimpleNamespace(
                    before_median_u=None,
                    after_median_u=None,
                )
                history = (
                    {
                        "applied_at": "2026-07-01 12:00:00",
                        "clean_u": 100.0,
                        "dirty_u": 50.0,
                    },
                )

                app.show_chart_legends_var.set(False)
                app._draw_plot(app.current, samples, summary, None)
                app._draw_learning_history(history)

                axes = (
                    app.u_axis,
                    app.balance_axis,
                    app.learning_history_axis,
                )
                self.assertTrue(all(axis.get_legend() is not None for axis in axes))
                self.assertTrue(
                    all(not axis.get_legend().get_visible() for axis in axes)
                )

                app.show_chart_legends_var.set(True)
                app._chart_legend_visibility_changed()
                self.assertTrue(
                    all(axis.get_legend().get_visible() for axis in axes)
                )
            finally:
                app.destroy()

    def test_implementation_history_shares_visibility_customize_and_export(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                history = (
                    {
                        "revision_id": "R1",
                        "applied_at": "2026-07-01 12:00:00",
                        "clean_u": 100.0,
                        "dirty_u": 50.0,
                    },
                    {
                        "revision_id": "R2",
                        "applied_at": "2026-07-15 12:00:00",
                        "clean_u": 110.0,
                        "dirty_u": 55.0,
                    },
                )
                app.last_implementation_history = history
                tags, rows = app._implementation_plot_data()
                self.assertEqual(
                    {tag.map_name for tag in tags},
                    {"IMPLEMENTED_CLEAN_U", "IMPLEMENTED_DIRTY_U"},
                )
                self.assertEqual(len(rows), 4)

                app.learning_show_dirty_var.set(False)
                app._draw_learning_history(history)
                self.assertEqual(
                    [line.get_gid() for line in app.learning_history_axis.lines],
                    ["Clean U used"],
                )

                app._open_learning_custom_chart()
                self.assertIsNotNone(app.learning_plot_window)
                self.assertIs(
                    app.learning_plot_window.canvas.toolbar,
                    app.learning_plot_window.python_toolbar,
                )

                destination = self.user_config_dir / "implemented_u.csv"
                with patch(
                    "lenz.u_value.app.filedialog.asksaveasfilename",
                    return_value=str(destination),
                ):
                    app._export_learning_history_csv()
                exported = destination.read_text(encoding="utf-8-sig")
                self.assertIn("applied_at,clean_u,dirty_u,revision_id", exported)
                self.assertIn("2026-07-15 12:00:00,110.0,55.0,R2", exported)
            finally:
                app.destroy()

    def test_applied_learning_setpoints_resolve_only_for_exact_conditions(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                equipment_id = str(app.current["id"])
                profile = app.learning_store.get_or_create_profile(
                    equipment_id,
                    (),
                )
                event = app.learning_store.save_event(
                    equipment_id,
                    occurred_at="2026-07-01 12:00:00",
                )
                app.learning_store.save_evidence(
                    equipment_id,
                    profile["profile_id"],
                    event["event_id"],
                    {
                        "included": True,
                        "dirty_stats": {"count": 1, "median": 10.0},
                        "clean_stats": {"count": 1, "median": 20.0},
                    },
                )
                second_event = app.learning_store.save_event(
                    equipment_id,
                    occurred_at="2026-07-15 12:00:00",
                )
                app.learning_store.save_evidence(
                    equipment_id,
                    profile["profile_id"],
                    second_event["event_id"],
                    {
                        "included": True,
                        "dirty_stats": {"count": 1, "median": 10.0},
                        "clean_stats": {"count": 1, "median": 20.0},
                    },
                )
                app.learning_store.recalculate(
                    equipment_id,
                    profile["profile_id"],
                    trigger="test",
                )
                app.learning_store.apply_current(equipment_id, ())
                default_item = app._collect_configuration()
                self.assertEqual(
                    (
                        app._with_resolved_setpoints(default_item)["clean_u"],
                        app._with_resolved_setpoints(default_item)["dirty_u"],
                    ),
                    (20.0, 10.0),
                )

                app.conditions = [
                    Condition(
                        TagIdentity("OTHER", "TestHistorian", "IP_ANALOGMAP"),
                        ">=",
                        1.0,
                    )
                ]
                other = app._with_resolved_setpoints(default_item)
                self.assertNotEqual(
                    (other["clean_u"], other["dirty_u"]),
                    (20.0, 10.0),
                )
            finally:
                app.destroy()

    def test_learning_worker_calculates_new_evidence_and_reuses_valid_cache(self):
        with patch("lenz.u_value.app.threading.Thread"):
            app = UValueApp()
            app.withdraw()
            try:
                item = app._collect_configuration()
                equipment_id = str(item["id"])
                profile = app.learning_store.get_or_create_profile(
                    equipment_id,
                    (),
                )
                event = app.learning_store.save_event(
                    equipment_id,
                    occurred_at="2026-07-10 12:00:00",
                )
                ranges = app._learning_ranges_from_analysis(
                    datetime(2026, 7, 7, 12),
                    datetime(2026, 7, 13, 12),
                    datetime(2026, 7, 10, 12),
                )
                @contextmanager
                def stream_rows(_request):
                    cursor = MagicMock()
                    cursor.fetchmany.side_effect = [[], []]
                    yield cursor

                repository = SimpleNamespace(
                    close=MagicMock(),
                    preload=MagicMock(),
                    stream=MagicMock(side_effect=stream_rows),
                )
                dirty_sample = SimpleNamespace(
                    u_value=10.0,
                    energy_balance_pct=5.0,
                )
                clean_sample = SimpleNamespace(
                    u_value=20.0,
                    energy_balance_pct=6.0,
                )
                with (
                    patch(
                        "lenz.u_value.app.HistorianRepository",
                        return_value=repository,
                    ),
                    patch(
                        "lenz.u_value.app.calculate_series",
                        side_effect=((dirty_sample,), (clean_sample,)),
                    ),
                    patch.object(
                        app,
                        "after",
                        side_effect=lambda _delay, callback: callback(),
                    ),
                ):
                    app._learning_worker(
                        item,
                        profile,
                        ((event, ranges),),
                        True,
                        "test:new",
                        420,
                    )
                repository.preload.assert_called_once()
                self.assertEqual(repository.stream.call_count, 2)
                preload_request = repository.preload.call_args.args[0]
                self.assertEqual(preload_request.start, datetime(2026, 7, 7, 12))
                self.assertEqual(preload_request.end, datetime(2026, 7, 13, 12))
                self.assertTrue(
                    all(
                        call.args[0].sample_seconds
                        == preload_request.sample_seconds == 420
                        for call in repository.stream.call_args_list
                    )
                )
                suggestion = app.learning_store.current_recommendation(
                    equipment_id,
                    (),
                )
                self.assertEqual(
                    (suggestion["clean_u"], suggestion["dirty_u"]),
                    (20.0, 10.0),
                )

                cached_profile = app.learning_store.profile(equipment_id, ())
                repository.preload.reset_mock()
                repository.stream.reset_mock()
                with (
                    patch(
                        "lenz.u_value.app.HistorianRepository",
                        return_value=repository,
                    ),
                    patch.object(
                        app,
                        "after",
                        side_effect=lambda _delay, callback: callback(),
                    ),
                ):
                    app._learning_worker(
                        item,
                        cached_profile,
                        ((event, ranges),),
                        False,
                        "test:cached",
                        420,
                    )
                repository.preload.assert_not_called()
                repository.stream.assert_not_called()
            finally:
                app.destroy()

    def test_no_condition_live_u_read_bypasses_query_materialization(self):
        identity = TagIdentity("HF", "S", "M")
        request = QueryRequest(
            selected_tags=(identity,),
            conditions=(),
            start=datetime(2026, 7, 1),
            end=datetime(2026, 7, 2),
        )

        repository = MagicMock(is_live=True)
        expected = [
            (request.start, identity.tag, 10.0, "", "", "", identity.server, identity.map_name, request.start)
        ]
        with patch("lenz.live_ip21.iter_history", return_value=iter(expected)) as history:
            rows = read_u_value_rows(repository, request)

        self.assertEqual(rows, expected)
        repository.validate.assert_called_once_with(request)
        repository.stream.assert_not_called()
        history.assert_called_once_with(
            [identity], request.start, request.end,
            sample_seconds=request.sample_seconds, progress_callback=None,
        )

    def test_conditioned_snapshot_u_read_keeps_query_engine_path(self):
        identity = TagIdentity("HF", "S", "M")
        request = QueryRequest(
            selected_tags=(identity,),
            conditions=(Condition(identity, ">=", 5.0),),
            start=datetime(2030, 7, 1),
            end=datetime(2030, 7, 2),
        )
        expected = [(request.start, identity.tag, 10.0)]
        repository = MagicMock(is_live=False)

        @contextmanager
        def stream(received):
            self.assertIs(received, request)
            yield SimpleNamespace(fetchmany=MagicMock(side_effect=[expected, []]))

        repository.stream.side_effect = stream
        with patch("lenz.live_ip21.iter_history") as history:
            rows = read_u_value_rows(repository, request)

        self.assertEqual(rows, expected)
        repository.validate.assert_called_once_with(request)
        history.assert_not_called()

    def test_u_window_schedules_background_aspen_prewarm(self):
        with patch.dict(
            "lenz.u_value.app.SOURCES",
            {"live": SimpleNamespace(kind="live-ip21", path=None)},
            clear=True,
        ):
            app = UValueApp()
        app.withdraw()
        try:
            self.assertIsNotNone(app._prewarm_after_id)
            app.after_cancel(app._prewarm_after_id)
            with patch("lenz.u_value.app.threading.Thread") as thread:
                app._start_live_prewarm()
                thread.assert_called_once()
                self.assertTrue(thread.call_args.kwargs["daemon"])
                thread.return_value.start.assert_called_once()
            self.assertEqual(app.status_var.get(), app._prewarm_message)
        finally:
            app.destroy()

    def test_exchanger_list_is_visible_after_first_layout(self) -> None:
        with patch.dict(
            "lenz.u_value.app.SOURCES",
            {"live": SimpleNamespace(kind="duckdb", path=None)},
            clear=True,
        ):
            app = UValueApp()
        try:
            app.attributes("-alpha", 0.0)
            app.geometry("960x600+0+0")
            app.update()

            self.assertGreaterEqual(app.main_pane.sashpos(0), 190)
            left = app.nametowidget(app.main_pane.panes()[0])
            self.assertGreater(left.winfo_width(), 150)
            self.assertTrue(left.winfo_ismapped())
        finally:
            app.destroy()


if __name__ == "__main__":
    unittest.main()
