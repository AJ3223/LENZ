from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from openpyxl import Workbook

from lenz.u_value.catalog import CatalogStore
from lenz.u_value.workbook_import import (
    TEMPLATE_TITLE,
    read_equipment_workbook,
    save_equipment_template,
)


def _add_template_sheet(
    workbook: Workbook,
    title: str,
    equipment_id: str,
    *,
    cold_side: bool = True,
    omit_role: str = "",
) -> None:
    worksheet = workbook.create_sheet(title)
    worksheet["A1"] = TEMPLATE_TITLE
    worksheet["B2"] = 2
    worksheet["B5"] = equipment_id
    worksheet["B6"] = f"Service for {equipment_id}"
    worksheet["B7"] = 125.0
    worksheet["B8"] = 110.0
    worksheet["B10"] = 1.0
    worksheet["B11"] = 1.0
    worksheet["B12"] = "auto"
    worksheet["B15"] = "fixed"
    worksheet["B16"] = 1.0
    worksheet["E15"] = "fixed"
    worksheet["E16"] = 1.0 if cold_side else None
    worksheet["B20"] = "lb/hr"
    worksheet["E20"] = "lb/hr"
    worksheet["B23"] = False
    worksheet["B24"] = 0.8
    worksheet["E23"] = False
    roles = (
        "hot_flow",
        "hot_temp_in",
        "hot_temp_out",
        "cold_flow",
        "cold_temp_in",
        "cold_temp_out",
        "hot_glycerine_pct",
        "cold_glycerine_pct",
    )
    for row_number, role in enumerate(roles, start=30):
        worksheet.cell(row_number, 1, role)
        if role == omit_role or (role == "cold_flow" and not cold_side):
            continue
        if role.endswith("glycerine_pct"):
            continue
        worksheet.cell(row_number, 2, f"{equipment_id}-{role}")
        worksheet.cell(row_number, 3, "TestHistorian")
        worksheet.cell(row_number, 4, "IP_ANALOGMAP")


class UValueWorkbookImportTests(unittest.TestCase):
    def test_generated_template_matches_parser_contract_without_old_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            template_path = Path(directory) / "lenz-template.xlsx"
            save_equipment_template(template_path)
            result = read_equipment_workbook(template_path)
            with ZipFile(template_path) as archive:
                self.assertFalse(any(name.startswith(("customXml/", "xl/externalLinks/")) for name in archive.namelist()))
        template = next(item for item in result.sheets if item.sheet_name == "HX Template")
        self.assertEqual(template.source_format, "template-v2")
        self.assertEqual(template.skipped_reason, "Blank template sheet (no Equipment ID).")

    def test_multiple_template_sheets_allow_valid_subset_and_one_side(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            path = Path(directory) / "multi.xlsx"
            workbook = Workbook()
            instructions = workbook.active
            instructions.title = "Instructions"
            instructions["A1"] = "How to use this workbook"
            _add_template_sheet(workbook, "HX 101", "TEST-HX-002")
            _add_template_sheet(
                workbook,
                "HX 102 hot only",
                "TEST-HX-003",
                cold_side=False,
            )
            _add_template_sheet(
                workbook,
                "HX 103 invalid",
                "TEST-HX-004",
                omit_role="cold_temp_out",
            )
            workbook.save(path)

            result = read_equipment_workbook(path)

        self.assertEqual(
            [item.equipment_id for item in result.importable_sheets],
            ["TEST-HX-002", "TEST-HX-003"],
        )
        self.assertEqual(
            [item.equipment_id for item in result.rejected_sheets],
            ["TEST-HX-004"],
        )
        hot_only = result.importable_sheets[1]
        self.assertEqual(hot_only.status, "Ready with warnings")
        self.assertTrue(
            any("Only the hot duty side" in issue.message for issue in hot_only.warnings)
        )
        self.assertEqual(len(result.skipped_sheets), 1)

    def test_template_spec_mtd_requires_a_positive_value_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            path = Path(directory) / "spec-mtd.xlsx"
            workbook = Workbook()
            workbook.remove(workbook.active)
            _add_template_sheet(workbook, "HX", "TEST-HX-002")
            worksheet = workbook["HX"]
            worksheet["E23"] = True
            worksheet["E24"] = None
            workbook.save(path)

            result = read_equipment_workbook(path)

        self.assertEqual(len(result.rejected_sheets), 1)
        self.assertTrue(
            any("spec-sheet MTD" in issue.message for issue in result.rejected_sheets[0].errors)
        )

    def test_template_imports_per_side_gpm_density(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            path = Path(directory) / "gpm.xlsx"
            workbook = Workbook()
            workbook.remove(workbook.active)
            _add_template_sheet(workbook, "HX", "TEST-HX-002")
            worksheet = workbook["HX"]
            worksheet["E20"] = "GPM"
            worksheet["E21"] = 8.25
            workbook.save(path)

            result = read_equipment_workbook(path)

        self.assertEqual(len(result.importable_sheets), 1)
        equipment = result.importable_sheets[0].equipment
        self.assertEqual(equipment["hot"]["flow"]["unit"], "lb_per_hr")
        self.assertEqual(equipment["cold"]["flow"]["unit"], "gpm")
        self.assertEqual(equipment["cold"]["flow"]["density_lb_per_gal"], 8.25)

    def test_template_import_trims_all_numeric_inputs_to_setup_precision(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            path = Path(directory) / "precision.xlsx"
            workbook = Workbook()
            workbook.remove(workbook.active)
            _add_template_sheet(workbook, "HX", "TEST-HX-002")
            worksheet = workbook["HX"]
            worksheet["B7"] = 25756.901043455342
            worksheet["B10"] = 0.24171169720181612
            worksheet["B16"] = 1.0000004123
            worksheet["E20"] = "GPM"
            worksheet["E21"] = 8.212345678
            workbook.save(path)

            result = read_equipment_workbook(path)

        equipment = result.importable_sheets[0].equipment
        self.assertEqual(equipment["area_ft2"], 25756.9)
        self.assertEqual(equipment["correction_factor"], 0.241712)
        self.assertEqual(equipment["hot"]["cp"]["value"], 1.0)
        self.assertEqual(
            equipment["cold"]["flow"]["density_lb_per_gal"],
            8.21235,
        )

    def test_gpm_only_side_without_density_reports_actionable_error(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            path = Path(directory) / "missing-density.xlsx"
            workbook = Workbook()
            workbook.remove(workbook.active)
            _add_template_sheet(
                workbook,
                "HX",
                "TEST-HX-002",
                cold_side=False,
            )
            worksheet = workbook["HX"]
            worksheet["B20"] = "GPM"
            worksheet["B21"] = None
            workbook.save(path)

            result = read_equipment_workbook(path)

        self.assertEqual(len(result.rejected_sheets), 1)
        issues = result.rejected_sheets[0].issues
        self.assertTrue(any("GPM flow requires density" in issue.message for issue in issues))

    def test_duplicate_equipment_ids_reject_all_duplicate_sheets(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            path = Path(directory) / "duplicates.xlsx"
            workbook = Workbook()
            workbook.remove(workbook.active)
            _add_template_sheet(workbook, "First", "TEST-HX-002")
            _add_template_sheet(workbook, "Second", "TEST-HX-002")
            workbook.save(path)

            result = read_equipment_workbook(path)

        self.assertFalse(result.importable_sheets)
        self.assertEqual(len(result.rejected_sheets), 2)
        self.assertTrue(
            all(
                any("multiple worksheets" in issue.message for issue in item.errors)
                for item in result.rejected_sheets
            )
        )

    def test_batch_save_is_atomic_and_restores_hidden_equipment(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            root = Path(directory)
            seed_path = root / "seed.json"
            override_path = root / "overrides.json"
            seed_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "defaults": {},
                        "equipment": [{"id": "TEST-HX-002", "service": "Old"}],
                    }
                ),
                encoding="utf-8",
            )
            override_path.write_text(
                json.dumps({"version": 1, "hidden_equipment": ["TEST-HX-002"]}),
                encoding="utf-8",
            )
            store = CatalogStore(seed_path=seed_path, override_path=override_path)

            store.save_overrides(
                (
                    {"id": "TEST-HX-002", "service": "Updated"},
                    {"id": "TEST-HX-003", "service": "New"},
                )
            )

            payload = json.loads(override_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["hidden_equipment"], [])
            self.assertEqual(
                set(payload["equipment"]),
                {"TEST-HX-002", "TEST-HX-003"},
            )
            self.assertEqual(
                {item["id"] for item in store.equipment},
                {"TEST-HX-002", "TEST-HX-003"},
            )


if __name__ == "__main__":
    unittest.main()
