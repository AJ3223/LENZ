from __future__ import annotations

import subprocess
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import duckdb
from openpyxl import Workbook, load_workbook

from lenz.config import SourceSpec
from lenz.database import HistorianRepository
from lenz.exporter import export_to_excel
from lenz.imports import (
    build_manual_import,
    infer_field_unit,
    load_transient_import,
    preview_import,
    rebuild_transient_import,
    review_import,
    transient_import_entries,
)
from lenz.models import Condition, QueryRequest, TagIdentity
from lenz.plotting import ExcelPlotOptions, plot_events, plot_series


LIVE_SOURCE = SourceSpec(
    key="live",
    label="Live Aspen IP.21 (test double)",
    path=None,
    table="live_history",
    timestamp_column="time_stamp",
    value_column="value",
    has_row_metadata=True,
    units_column="units",
    kind="live-ip21",
)


class TransientImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(__file__).parent / "_runtime_imports"
        self.root.mkdir(exist_ok=True)
        self.quality_path = self.root / "quality.csv"
        self.maintenance_path = self.root / "maintenance.csv"
        self.duplicate_path = self.root / "duplicate_quality.csv"
        self.formula_path = self.root / "formula_quality.csv"
        self.two_header_path = self.root / "two_headers.csv"
        self.workbook_path = self.root / "operator_workbook.xlsx"
        self.serial_workbook_path = self.root / "excel_serial_dates.xlsx"
        self.snapshot_path = self.root / "snapshot.duckdb"
        self.export_path = self.root / "import_export.xlsx"
        self.quality_path.write_text(
            "Sampled Date,Viscosity,Grade\n"
            "2026-07-27 07:35:42,18.4,A\n"
            "2026-07-27 07:36:05,19.1,B\n",
            encoding="utf-8",
        )
        self.maintenance_path.write_text(
            "Open Timestamp,Work Order,Repair Hours\n"
            "2026-07-27 07:35:10,WO-1,2.5\n",
            encoding="utf-8",
        )
        self.duplicate_path.write_text(
            "Sampled Date,Viscosity\n"
            "2026-07-27 07:35:10,18.0\n"
            "2026-07-27 07:35:50,22.0\n",
            encoding="utf-8",
        )
        self.formula_path.write_text(
            "Sampled Date,Viscosity,Grade\n"
            "2026-07-27 07:35:42,18.4,=1+1\n",
            encoding="utf-8",
        )
        self.two_header_path.write_text(
            "Date,Lab A,Lab B\n"
            "2026-07-27 07:35:42,18.4,220\n"
            "2026-07-27 07:36:05,19.1,225\n",
            encoding="utf-8",
        )
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Operator Data"
        sheet.append(("Timestamp", "Viscosity", "State"))
        sheet.append((datetime(2026, 7, 27, 7, 35, 42), 18.4, "RUNNING"))
        sheet.append((datetime(2026, 7, 27, 7, 36, 5), 19.1, "RUNNING"))
        workbook.save(self.workbook_path)
        workbook.close()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Excel Serial Data"
        sheet.append(("Timestamp", "Event"))
        sheet.append((46225.5, "F31"))
        sheet.append((46225.75, "After Change"))
        workbook.save(self.serial_workbook_path)
        workbook.close()
        connection = duckdb.connect(str(self.snapshot_path))
        connection.execute(
            """
            CREATE TABLE ip21_history (
                time_stamp TIMESTAMP, area VARCHAR, tag VARCHAR, server VARCHAR,
                map VARCHAR, value DOUBLE, description VARCHAR, units VARCHAR
            );
            INSERT INTO ip21_history VALUES
              ('2026-07-27 07:35:00', 'A', 'FLOW-1', 'TestHistorian',
               'UNIQ_ANALOGPVMAP', 100, 'Flow', 'lb/h'),
              ('2026-07-27 07:36:00', 'A', 'FLOW-1', 'TestHistorian',
               'UNIQ_ANALOGPVMAP', 80, 'Flow', 'lb/h');
            """
        )
        connection.close()

    def tearDown(self) -> None:
        for path in self.root.iterdir():
            path.unlink()
        self.root.rmdir()

    def test_quality_import_is_in_memory_minute_aligned_and_keeps_text(self) -> None:
        item = load_transient_import(self.quality_path, "quality")
        self.assertEqual(item.timestamp_column, "Sampled Date")
        self.assertEqual(item.source_rows, 2)
        self.assertEqual(len(item.tags), 2)
        self.assertEqual(item.rows[0].time_stamp.second, 0)
        self.assertEqual(item.rows[0].source_time.second, 42)
        by_name = {tag.tag: tag for tag in item.tags}
        self.assertTrue(by_name["Quality: Viscosity"].numeric)
        self.assertFalse(by_name["Quality: Grade"].numeric)

    def test_generic_data_import_replaces_file_type_specific_workflows(self) -> None:
        item = load_transient_import(self.quality_path, "data")
        by_name = {tag.tag: tag for tag in item.tags}

        self.assertEqual(item.kind, "data")
        self.assertEqual(item.timestamp_column, "Sampled Date")
        self.assertIn("Imported: Viscosity", by_name)
        self.assertIn("Imported: Grade", by_name)
        self.assertTrue(by_name["Imported: Viscosity"].numeric)
        self.assertFalse(by_name["Imported: Grade"].numeric)

    def test_duplicate_and_blank_headers_are_made_globally_unique(self) -> None:
        path = self.root / "duplicate_headers.csv"
        path.write_text(
            "Date,Value,value,Value.1,,Column 5\n"
            "2026-07-27 07:35:42,1,2,3,4,5\n",
            encoding="utf-8",
        )

        item = load_transient_import(path, "data")

        names = [tag.tag for tag in item.tags]
        self.assertEqual(
            names,
            [
                "Imported: Value",
                "Imported: value.1",
                "Imported: Value.1.1",
                "Imported: Column 5",
                "Imported: Column 5.1",
            ],
        )
        self.assertEqual(len({name.casefold() for name in names}), len(names))
        self.assertEqual([row.value_num for row in item.rows], [1, 2, 3, 4, 5])

    def test_invalid_timestamp_rows_are_reported_and_do_not_change_field_type(self) -> None:
        path = self.root / "partly_malformed.csv"
        path.write_text(
            "Date,Reading\n"
            "not-a-date,operator note\n"
            "2026-07-27 07:35:42,0\n",
            encoding="utf-8",
        )

        item = load_transient_import(path, "data")

        self.assertEqual(item.source_rows, 1)
        self.assertEqual(item.skipped_source_rows, 1)
        self.assertEqual(len(item.rows), 1)
        self.assertTrue(item.tags[0].numeric)
        self.assertEqual(item.rows[0].value_num, 0.0)

    def test_import_review_defaults_empty_identifier_and_constant_fields_off(self) -> None:
        path = self.root / "review_quality.csv"
        path.write_text(
            "Sampled Date,Id numeric,Sampling point,% water,APHA color,pH,Empty,Photo\n"
            "2026-07-01 08:00,1,TK-199,23.4,5,7.1,,Yes\n"
            "2026-07-01 08:00,2,TK-199,24.1,6,7.2,,No\n"
            "bad-date,3,TK-199,99,99,99,,Bad\n"
            "2026-07-01 08:00,2,TK-199,24.1,6,7.2,,No\n",
            encoding="utf-8",
        )

        review = review_import(path, "quality")
        fields = {field.source_column: field for field in review.fields}

        self.assertEqual(review.timestamp_column, "Sampled Date")
        self.assertEqual(review.source_rows, 4)
        self.assertEqual(review.usable_source_rows, 3)
        self.assertEqual(review.skipped_date_rows, 1)
        self.assertEqual(review.duplicate_rows, 1)
        self.assertEqual(review.duplicate_timestamp_rows, 2)
        self.assertFalse(fields["Id numeric"].default_include)
        self.assertTrue(fields["Id numeric"].identifier_like)
        self.assertFalse(fields["Sampling point"].default_include)
        self.assertTrue(fields["Sampling point"].constant)
        self.assertFalse(fields["Empty"].default_include)
        self.assertEqual(fields["Empty"].populated_count, 0)
        self.assertTrue(fields["% water"].default_include)
        self.assertEqual(fields["% water"].unit, "%")
        self.assertEqual(fields["APHA color"].unit, "APHA")
        self.assertEqual(fields["pH"].unit, "pH")
        self.assertEqual(fields["Photo"].detected_type, "Text")

    def test_selective_import_applies_aliases_units_and_keeps_source_untouched(self) -> None:
        path = self.root / "selective_quality.csv"
        original = (
            "Sampled Date,Id numeric,% water,Operator note\n"
            "2026-07-01 08:00,1,23.4,Source changed\n"
            "2026-07-01 09:00,2,24.1,\n"
        )
        path.write_text(original, encoding="utf-8")

        item = load_transient_import(
            path,
            "quality",
            included_columns=("% water",),
            aliases={"% water": "TK-199 sampled moisture"},
            units={"% water": "wt %"},
        )

        self.assertEqual(path.read_text(encoding="utf-8"), original)
        self.assertEqual(len(item.tags), 1)
        self.assertEqual(item.tags[0].tag, "Quality: TK-199 sampled moisture")
        self.assertEqual(item.tags[0].units, "wt %")
        self.assertIn("'% water'", item.tags[0].description)
        self.assertEqual([row.value_num for row in item.rows], [23.4, 24.1])

    def test_selective_import_rejects_unknown_fields_and_duplicate_aliases(self) -> None:
        with self.assertRaisesRegex(ValueError, "not present"):
            load_transient_import(
                self.quality_path,
                "quality",
                included_columns=("Missing",),
            )
        with self.assertRaisesRegex(ValueError, "display names must be unique"):
            load_transient_import(
                self.quality_path,
                "quality",
                included_columns=("Viscosity", "Grade"),
                aliases={"Viscosity": "Result", "Grade": "result"},
            )

    def test_field_unit_inference_is_conservative(self) -> None:
        self.assertEqual(infer_field_unit("Moisture (%)"), "%")
        self.assertEqual(infer_field_unit("Final pH @ 25 C"), "pH")
        self.assertEqual(
            infer_field_unit("DEMO_PH / pH of test solution"),
            "pH",
        )
        self.assertEqual(infer_field_unit("APHA color"), "APHA")
        self.assertEqual(infer_field_unit("Acid value"), "")

    def test_tank_number_defaults_off_as_identifier_even_when_it_varies(self) -> None:
        path = self.root / "tank_quality.csv"
        path.write_text(
            "Sampled Date,Tank number,Moisture\n"
            "2026-07-01 08:00,TK-199,23.4\n"
            "2026-07-01 09:00,TK-202,24.1\n",
            encoding="utf-8",
        )

        review = review_import(path, "quality")
        tank = next(
            field for field in review.fields if field.source_column == "Tank number"
        )

        self.assertTrue(tank.identifier_like)
        self.assertFalse(tank.constant)
        self.assertFalse(tank.default_include)

    def test_manual_data_accepts_numeric_zero_headers_and_values(self) -> None:
        item = build_manual_import(
            [(datetime(2026, 7, 27, 7, 35), 0, 0)],
            name="Zero check",
        )

        self.assertEqual(item.tags[0].tag, "Manual: 0")
        self.assertTrue(item.tags[0].numeric)
        self.assertEqual(item.rows[0].value_text, "0")
        self.assertEqual(item.rows[0].value_num, 0.0)

    def test_partial_manual_timestamps_are_rejected(self) -> None:
        for partial in ("12:30", "2026"):
            with self.subTest(partial=partial):
                with self.assertRaisesRegex(ValueError, "invalid date/time"):
                    build_manual_import([(partial, "Reading", "1")])

    def test_malformed_comma_grouping_is_not_reinterpreted_as_a_number(self) -> None:
        item = build_manual_import(
            [("2026-07-27 07:35", "Reading", "1,2")]
        )

        self.assertFalse(item.tags[0].numeric)
        self.assertIsNone(item.rows[0].value_num)

    def test_two_numeric_file_headers_can_be_charted_together_over_time(self) -> None:
        item = load_transient_import(self.two_header_path, "data")
        repository = HistorianRepository(LIVE_SOURCE)
        repository.set_imports([item])
        request = QueryRequest(
            selected_tags=item.tags,
            conditions=(),
            start=datetime(2026, 7, 27, 7, 35),
            end=datetime(2026, 7, 27, 7, 36),
        )

        rows = repository.preview(request, 100)
        series = plot_series(rows, item.tags)

        self.assertEqual(len(item.tags), 2)
        self.assertEqual(
            {tag.tag for tag in item.tags},
            {"Imported: Lab A", "Imported: Lab B"},
        )
        self.assertTrue(all(len(series[tag.key][0]) == 2 for tag in item.tags))
        repository.close()

    def test_excel_workbook_import_uses_first_sheet_without_native_arrow(self) -> None:
        headers, timestamp_column, preview = preview_import(
            self.workbook_path,
            "data",
        )
        item = load_transient_import(self.workbook_path, "data")

        self.assertEqual(
            headers,
            ["Timestamp", "Viscosity", "State"],
        )
        self.assertEqual(timestamp_column, "Timestamp")
        self.assertEqual(preview[0]["Viscosity"], "18.4")
        self.assertEqual(item.source_rows, 2)
        self.assertEqual(
            {tag.tag for tag in item.tags},
            {"Imported: Viscosity", "Imported: State"},
        )
        self.assertEqual(
            [row.source_time.second for row in item.rows if row.identity.numeric],
            [42, 5],
        )

        code = (
            "import sys;"
            "from pathlib import Path;"
            "from lenz.imports import load_transient_import;"
            f"item=load_transient_import(Path({str(self.workbook_path)!r}),'data');"
            "assert item.source_rows == 2;"
            "assert sys.modules.get('pyarrow') is None;"
            "print('WORKBOOK_IMPORT_NO_ARROW')"
        )
        completed = subprocess.run(
            [sys.executable, "-c", code],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg=f"{completed.stdout}\n{completed.stderr}",
        )
        self.assertIn("WORKBOOK_IMPORT_NO_ARROW", completed.stdout)

    def test_excel_serial_timestamp_is_converted_with_fractional_time(self) -> None:
        item = load_transient_import(self.serial_workbook_path, "data")

        self.assertEqual(item.source_rows, 2)
        self.assertEqual(
            [row.source_time for row in item.rows],
            [
                datetime(2026, 7, 22, 12, 0),
                datetime(2026, 7, 22, 18, 0),
            ],
        )
        self.assertEqual(
            [row.value_text for row in item.rows],
            ["F31", "After Change"],
        )
        self.assertFalse(item.tags[0].numeric)

    def test_text_only_import_is_available_to_chart_event_markers(self) -> None:
        item = load_transient_import(self.serial_workbook_path, "data")
        event = item.tags[0]
        repository = HistorianRepository(LIVE_SOURCE)
        repository.set_imports([item])
        request = QueryRequest(
            selected_tags=(event,),
            conditions=(),
            start=datetime(2026, 7, 22, 0, 0),
            end=datetime(2026, 7, 22, 23, 59),
        )

        rows = repository.chart_rows(request)
        events = plot_events(rows, (event,))

        self.assertEqual([row[2] for row in rows], ["F31", "After Change"])
        self.assertEqual(
            events[event.key],
            (
                [datetime(2026, 7, 22, 12, 0), datetime(2026, 7, 22, 18, 0)],
                ["F31", "After Change"],
            ),
        )
        repository.close()

    def test_parquet_import_uses_duckdb_without_native_arrow(self) -> None:
        parquet_path = self.root / "operator_data.parquet"
        escaped_path = parquet_path.as_posix().replace("'", "''")
        connection = duckdb.connect(":memory:")
        connection.execute(
            f"""
            COPY (
                SELECT
                    TIMESTAMP '2026-07-27 07:35:42' AS Timestamp,
                    18.4::DOUBLE AS Viscosity,
                    'RUNNING'::VARCHAR AS State
            ) TO '{escaped_path}' (FORMAT PARQUET)
            """
        )
        connection.close()

        item = load_transient_import(parquet_path, "data")

        self.assertEqual(item.source_rows, 1)
        self.assertEqual(
            {tag.tag for tag in item.tags},
            {"Imported: Viscosity", "Imported: State"},
        )

    def test_manual_data_supports_repeated_and_different_headers_and_dates(self) -> None:
        item = build_manual_import(
            [
                ("2026-07-27 07:35:42", "Viscosity", "18.4"),
                ("2026-07-27 07:36:05", "Viscosity", "19.1"),
                ("2026-07-27 07:35:10", "Work Order", "WO-1"),
            ],
            name="Operator readings",
        )
        by_name = {tag.tag: tag for tag in item.tags}

        self.assertEqual(item.kind, "manual")
        self.assertEqual(item.source_rows, 3)
        self.assertEqual(len(item.tags), 2)
        self.assertTrue(by_name["Manual: Viscosity"].numeric)
        self.assertFalse(by_name["Manual: Work Order"].numeric)
        self.assertEqual(
            [row.time_stamp.second for row in item.rows],
            [0, 0, 0],
        )
        self.assertEqual(
            [row.source_time.second for row in item.rows],
            [42, 5, 10],
        )

    def test_imported_data_can_be_edited_added_and_deleted(self) -> None:
        item = load_transient_import(self.two_header_path, "data")
        entries = transient_import_entries(item)
        entries[0] = ("2026-07-27 07:35:42", "Lab A", "25.0")
        entries = [
            entry
            for entry in entries
            if not (entry[0].startswith("2026-07-27 07:36") and entry[1] == "Lab B")
        ]
        entries.append(("2026-07-27 07:37:05", "Lab C", "300"))

        rebuilt = rebuild_transient_import(
            item,
            entries,
            name="Edited lab data",
        )

        self.assertEqual(rebuilt.import_id, item.import_id)
        self.assertEqual(rebuilt.kind, "data")
        self.assertEqual(rebuilt.name, "Edited lab data")
        self.assertEqual(
            {tag.tag for tag in rebuilt.tags},
            {"Imported: Lab A", "Imported: Lab B", "Imported: Lab C"},
        )
        self.assertIn("25.0", [row.value_text for row in rebuilt.rows])
        self.assertNotIn(
            ("2026-07-27 07:36:05", "Lab B", "225"),
            transient_import_entries(rebuilt),
        )

    def test_manual_data_uses_the_same_conditions_as_file_imports(self) -> None:
        source = SourceSpec(
            key="snapshot",
            label="Snapshot",
            path=self.snapshot_path,
            table="ip21_history",
            timestamp_column="time_stamp",
            value_column="value",
            has_row_metadata=True,
            units_column="units",
        )
        manual = build_manual_import(
            [
                ("2026-07-27 07:35:42", "Viscosity", "18.4"),
                ("2026-07-27 07:36:05", "Viscosity", "19.1"),
            ]
        )
        viscosity = manual.tags[0]
        flow = TagIdentity(
            "FLOW-1",
            "TestHistorian",
            "UNIQ_ANALOGPVMAP",
            units="lb/h",
        )
        repository = HistorianRepository(source)
        repository.set_imports([manual])
        request = QueryRequest(
            selected_tags=(viscosity,),
            conditions=(Condition(flow, ">=", 90),),
            start=datetime(2026, 7, 27, 7, 35),
            end=datetime(2026, 7, 27, 7, 36),
        )

        rows = repository.preview(request, 100)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "Manual: Viscosity")
        self.assertEqual(float(rows[0][2]), 18.4)

        live = HistorianRepository(LIVE_SOURCE)
        live.set_imports([manual])
        live_history = iter(
            [
                (
                    datetime(2026, 7, 27, 7, 35),
                    flow.tag,
                    100.0,
                    flow.units,
                    flow.area,
                    flow.description,
                    flow.server,
                    flow.map_name,
                    datetime(2026, 7, 27, 7, 35),
                ),
                (
                    datetime(2026, 7, 27, 7, 36),
                    flow.tag,
                    80.0,
                    flow.units,
                    flow.area,
                    flow.description,
                    flow.server,
                    flow.map_name,
                    datetime(2026, 7, 27, 7, 36),
                ),
            ]
        )
        with patch("lenz.live_ip21.iter_history", return_value=live_history):
            live_rows = live.preview(request, 100)

        self.assertEqual(live_rows, rows)
        live.close()
        repository.close()

    def test_import_row_limit_fails_cleanly_before_full_materialization(self) -> None:
        with patch("lenz.imports.MAX_IMPORT_SOURCE_ROWS", 1):
            with self.assertRaisesRegex(ValueError, "1 source rows"):
                load_transient_import(self.quality_path, "quality")

    def test_quality_and_maintenance_work_with_live_conditions_and_removal(self) -> None:
        quality = load_transient_import(self.quality_path, "quality")
        maintenance = load_transient_import(self.maintenance_path, "maintenance")
        viscosity = next(tag for tag in quality.tags if tag.tag == "Quality: Viscosity")
        repair_hours = next(
            tag for tag in maintenance.tags if tag.tag == "Maintenance: Repair Hours"
        )
        flow = TagIdentity("FLOW-1", "TestHistorian", "UNIQ_ANALOGPVMAP")
        temperature = TagIdentity("TEMP-1", "TestHistorian", "UNIQ_ANALOGPVMAP")
        live_rows = iter(
            [
                (
                    datetime(2026, 7, 27, 7, 35),
                    flow.tag,
                    100.0,
                    "",
                    "",
                    "",
                    flow.server,
                    flow.map_name,
                ),
                (
                    datetime(2026, 7, 27, 7, 35),
                    temperature.tag,
                    250.0,
                    "",
                    "",
                    "",
                    temperature.server,
                    temperature.map_name,
                ),
                (
                    datetime(2026, 7, 27, 7, 36),
                    flow.tag,
                    80.0,
                    "",
                    "",
                    "",
                    flow.server,
                    flow.map_name,
                ),
                (
                    datetime(2026, 7, 27, 7, 36),
                    temperature.tag,
                    220.0,
                    "",
                    "",
                    "",
                    temperature.server,
                    temperature.map_name,
                ),
            ]
        )
        repository = HistorianRepository(LIVE_SOURCE)
        repository.set_imports([quality, maintenance])
        request = QueryRequest(
            selected_tags=(viscosity, repair_hours),
            conditions=(
                Condition(flow, ">=", 90),
                Condition(temperature, ">=", 240),
            ),
            start=datetime(2026, 7, 27, 7, 35),
            end=datetime(2026, 7, 27, 7, 36),
        )
        with patch("lenz.live_ip21.iter_history", return_value=live_rows):
            rows = repository.preview(request, 100)
        self.assertEqual({row[1] for row in rows}, {viscosity.tag, repair_hours.tag})
        self.assertEqual({row[2] for row in rows}, {18.4, 2.5})

        repository.set_imports([maintenance])
        with patch("lenz.live_ip21.iter_history", return_value=iter(live_rows)):
            removed_summary = repository.summarize(
                QueryRequest(
                    selected_tags=(viscosity,),
                    conditions=(),
                    start=request.start,
                    end=request.end,
                )
            )
        self.assertEqual(removed_summary.result_rows, 0)

    def test_imported_files_work_with_a_read_only_snapshot_source(self) -> None:
        source = SourceSpec(
            key="snapshot",
            label="Snapshot",
            path=self.snapshot_path,
            table="ip21_history",
            timestamp_column="time_stamp",
            value_column="value",
            has_row_metadata=True,
            units_column="units",
        )
        repository = HistorianRepository(source)
        quality = load_transient_import(self.quality_path, "quality")
        viscosity = next(
            tag for tag in quality.tags if tag.tag == "Quality: Viscosity"
        )
        flow = TagIdentity(
            "FLOW-1",
            "TestHistorian",
            "UNIQ_ANALOGPVMAP",
            units="lb/h",
        )
        repository.set_imports([quality])
        request = QueryRequest(
            selected_tags=(flow, viscosity),
            conditions=(Condition(flow, ">=", 90),),
            start=datetime(2026, 7, 27, 7, 35),
            end=datetime(2026, 7, 27, 7, 36),
        )

        rows = repository.preview(request, 100)

        self.assertEqual({row[1] for row in rows}, {flow.tag, viscosity.tag})
        self.assertEqual(repository.summarize(request).matching_timestamps, 1)
        repository.close()

    def test_live_and_plant_context_follow_the_same_query_contract(self) -> None:
        source = SourceSpec(
            key="snapshot",
            label="Snapshot",
            path=self.snapshot_path,
            table="ip21_history",
            timestamp_column="time_stamp",
            value_column="value",
            has_row_metadata=True,
            units_column="units",
        )
        quality = load_transient_import(self.quality_path, "quality")
        viscosity = next(
            tag for tag in quality.tags if tag.tag == "Quality: Viscosity"
        )
        flow = TagIdentity(
            "FLOW-1",
            "TestHistorian",
            "UNIQ_ANALOGPVMAP",
            area="A",
            description="Flow",
            units="lb/h",
        )
        request = QueryRequest(
            selected_tags=(flow, viscosity),
            conditions=(Condition(flow, ">=", 90),),
            start=datetime(2026, 7, 27, 7, 35),
            end=datetime(2026, 7, 27, 7, 36),
        )

        snapshot = HistorianRepository(source)
        snapshot.set_imports([quality])
        snapshot_rows = snapshot.preview(request, 100)
        snapshot_summary = snapshot.summarize(request)
        snapshot_chart_rows = snapshot.chart_rows(request)

        live = HistorianRepository(LIVE_SOURCE)
        live.set_imports([quality])
        live_history = iter(
            [
                (
                    datetime(2026, 7, 27, 7, 35),
                    flow.tag,
                    100.0,
                    flow.units,
                    flow.area,
                    flow.description,
                    flow.server,
                    flow.map_name,
                    datetime(2026, 7, 27, 7, 35),
                ),
                (
                    datetime(2026, 7, 27, 7, 36),
                    flow.tag,
                    80.0,
                    flow.units,
                    flow.area,
                    flow.description,
                    flow.server,
                    flow.map_name,
                    datetime(2026, 7, 27, 7, 36),
                ),
            ]
        )
        with patch("lenz.live_ip21.iter_history", return_value=live_history):
            live_rows = live.preview(request, 100)
            live_summary = live.summarize(request)
            live_chart_rows = live.chart_rows(request)

        self.assertEqual(live_rows, snapshot_rows)
        self.assertEqual(live_summary, snapshot_summary)
        self.assertEqual(live_chart_rows, snapshot_chart_rows)
        live.close()
        snapshot.close()

    def test_live_text_values_remain_visible(self) -> None:
        status_tag = TagIdentity(
            "UNIT-STATUS",
            "TestHistorian",
            "IP_TEXTMAP",
            numeric=False,
        )
        repository = HistorianRepository(LIVE_SOURCE)
        request = QueryRequest(
            selected_tags=(status_tag,),
            conditions=(),
            start=datetime(2026, 7, 27, 7, 35),
            end=datetime(2026, 7, 27, 7, 35),
        )
        rows = iter(
            [
                (
                    datetime(2026, 7, 27, 7, 35),
                    status_tag.tag,
                    "RUNNING",
                    "",
                    "",
                    "",
                    status_tag.server,
                    status_tag.map_name,
                )
            ]
        )

        with patch("lenz.live_ip21.iter_history", return_value=rows):
            preview = repository.preview(request, 10)

        self.assertEqual(preview[0][2], "RUNNING")
        self.assertEqual(repository.summarize(request).result_rows, 1)
        repository.close()

    def test_live_discrete_chart_keeps_same_minute_transitions(self) -> None:
        discrete = TagIdentity("118FILTER_TEXTB", "TEST-ALIAS", "IP_DiscreteMap")
        aligned = datetime(2026, 7, 27, 7, 35)
        repository = HistorianRepository(LIVE_SOURCE)
        request = QueryRequest(
            selected_tags=(discrete,),
            conditions=(),
            start=aligned,
            end=aligned,
        )
        live_rows = iter(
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
            for second, value in ((10, 1.0), (35, 2.0), (50, 3.0))
        )

        with patch("lenz.live_ip21.iter_history", return_value=live_rows):
            rows = repository.chart_rows(request)

        times, values = plot_series(rows, (discrete,))[discrete.key]
        self.assertEqual([timestamp.second for timestamp in times], [10, 35, 50])
        self.assertEqual(values, [1.0, 2.0, 3.0])
        repository.close()

    def test_duplicate_values_cannot_satisfy_conflicting_conditions(self) -> None:
        quality = load_transient_import(self.duplicate_path, "quality")
        viscosity = quality.tags[0]
        repository = HistorianRepository(LIVE_SOURCE)
        repository.set_imports([quality])
        request = QueryRequest(
            selected_tags=(viscosity,),
            conditions=(
                Condition(viscosity, "<", 19),
                Condition(viscosity, ">", 21),
            ),
            start=datetime(2026, 7, 27, 7, 35),
            end=datetime(2026, 7, 27, 7, 35),
        )

        self.assertEqual(repository.summarize(request).result_rows, 0)
        repository.close()

    def test_wide_export_uses_latest_source_value_within_a_minute(self) -> None:
        quality = load_transient_import(self.duplicate_path, "quality")
        viscosity = quality.tags[0]
        repository = HistorianRepository(LIVE_SOURCE)
        repository.set_imports([quality])
        request = QueryRequest(
            selected_tags=(viscosity,),
            conditions=(),
            start=datetime(2026, 7, 27, 7, 35),
            end=datetime(2026, 7, 27, 7, 35),
        )
        summary = repository.summarize(request)

        export_to_excel(
            repository,
            request,
            summary,
            self.export_path,
            excel_options=ExcelPlotOptions(include_raw_data=True),
        )

        workbook = load_workbook(self.export_path, data_only=False)
        try:
            self.assertEqual(workbook["Wide Data"]["B2"].value, 22.0)
            source_times = [
                row[8].value
                for row in workbook["Raw Data"].iter_rows(min_row=2)
            ]
            self.assertEqual(
                [value.second for value in source_times],
                [10, 50],
            )
        finally:
            workbook.close()
            repository.close()

    def test_import_export_keeps_numbers_numeric_and_escapes_formula_text(self) -> None:
        quality = load_transient_import(self.formula_path, "quality")
        by_name = {tag.tag: tag for tag in quality.tags}
        viscosity = by_name["Quality: Viscosity"]
        grade = by_name["Quality: Grade"]
        repository = HistorianRepository(LIVE_SOURCE)
        repository.set_imports([quality])
        request = QueryRequest(
            selected_tags=(viscosity, grade),
            conditions=(),
            start=datetime(2026, 7, 27, 7, 35),
            end=datetime(2026, 7, 27, 7, 35),
        )
        summary = repository.summarize(request)

        export_to_excel(
            repository,
            request,
            summary,
            self.export_path,
            plot_tags=(viscosity,),
            excel_options=ExcelPlotOptions(include_raw_data=True),
        )

        workbook = load_workbook(
            self.export_path,
            read_only=False,
            data_only=False,
        )
        try:
            self.assertIsInstance(workbook["Wide Data"]["B2"].value, float)
            self.assertEqual(workbook["Wide Data"]["B2"].value, 18.4)
            self.assertEqual(workbook["Wide Data"]["C2"].value, "'=1+1")
            raw_values = {
                row[1].value: row[2].value
                for row in workbook["Raw Data"].iter_rows(min_row=2)
            }
            self.assertEqual(raw_values[viscosity.tag], 18.4)
            self.assertEqual(raw_values[grade.tag], "'=1+1")
        finally:
            workbook.close()
            repository.close()


if __name__ == "__main__":
    unittest.main()
