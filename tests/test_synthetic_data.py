from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import duckdb

from lenz.config import (
    DEFAULT_SYNTHETIC_DB_PATH,
    SNAPSHOT_DB_PATH_ENV,
    SNAPSHOT_MODE_ENV,
    SYNTHETIC_TEST_MODE_ENV,
    SourceSpec,
    default_source,
)
from lenz.database import HistorianRepository
from lenz.event_study.analysis import run_analysis
from lenz.event_study.models import AnalysisRequest
from lenz.event_study.study_config import (
    identity_from_dict,
    metadata_from_dict,
    settings_from_dict,
)
from lenz.synthetic_data import (
    DEMO_TAGS,
    build_tag_profiles,
    ensure_default_demo,
    demo_event_study_profiles,
    generate_synthetic_snapshot,
    synthetic_value,
    write_demo_study_config,
)
from lenz.u_value.calculation import calculate_sample


ROOT = Path(__file__).resolve().parents[1]


def _casefold_key(server: str, map_name: str, tag: str) -> tuple[str, str, str]:
    return server.casefold(), map_name.casefold(), tag.casefold()


class SyntheticProfileTests(unittest.TestCase):
    def test_profiles_cover_fictional_equipment_and_demo_study(self) -> None:
        profiles = build_tag_profiles(ROOT)
        generated_keys = {
            _casefold_key(profile.server, profile.map_name, profile.tag)
            for profile in profiles
        }

        equipment_payload = json.loads(
            (ROOT / "config" / "u_value_equipment.seed.json").read_text(
                encoding="utf-8"
            )
        )
        expected_keys: set[tuple[str, str, str]] = set()
        for equipment in equipment_payload["equipment"]:
            for binding in equipment.get("tags", {}).values():
                if binding.get("tag"):
                    expected_keys.add(
                        _casefold_key(
                            binding["server"], binding["map"], binding["tag"]
                        )
                    )

        self.assertTrue(expected_keys.issubset(generated_keys))
        self.assertTrue(
            {
                _casefold_key(profile.server, profile.map_name, profile.tag)
                for profile in demo_event_study_profiles()
            }.issubset(generated_keys)
        )
        self.assertEqual(len(generated_keys), len(profiles))
        self.assertTrue(all(profile.server == 'LENZ-DEMO' for profile in profiles))
        self.assertTrue(all(profile.tag.startswith('DEMO-HX-') for profile in profiles))

    def test_configured_heat_exchanger_values_are_coupled_and_recover(self) -> None:
        profiles = build_tag_profiles(
            ROOT,
            include_demo=False,
        )
        payload = json.loads(
            (ROOT / "config" / "u_value_equipment.seed.json").read_text(
                encoding="utf-8"
            )
        )
        equipment = next(
            item for item in payload["equipment"] if item["id"] == "DEMO-HX-101"
        )
        by_key = {
            _casefold_key(profile.server, profile.map_name, profile.tag): profile
            for profile in profiles
        }

        def readings_at(minute_index: int) -> dict[str, float]:
            timestamp = datetime(2026, 8, 1) + timedelta(minutes=minute_index)
            readings: dict[str, float] = {}
            for role, binding in equipment["tags"].items():
                if not binding.get("tag"):
                    continue
                profile = by_key[
                    _casefold_key(binding["server"], binding["map"], binding["tag"])
                ]
                readings[role] = synthetic_value(
                    profile,
                    minute_index=minute_index,
                    timestamp=timestamp,
                    seed=741,
                )
            return readings

        dirty_readings = readings_at(3 * 24 * 60 - 90)
        clean_readings = readings_at(3 * 24 * 60 + 90)
        dirty = calculate_sample(
            equipment,
            datetime(2026, 8, 3, 22, 30),
            dirty_readings,
            {},
        )
        clean = calculate_sample(
            equipment,
            datetime(2026, 8, 4, 1, 30),
            clean_readings,
            {},
        )

        self.assertIsNotNone(dirty)
        self.assertIsNotNone(clean)
        assert dirty is not None and clean is not None
        self.assertGreater(clean.u_value, dirty.u_value * 1.12)
        self.assertLess(dirty.energy_balance_pct or 100.0, 12.0)
        self.assertLess(clean.energy_balance_pct or 100.0, 12.0)
        self.assertGreater(dirty_readings["hot_temp_in"], dirty_readings["hot_temp_out"])
        self.assertGreater(
            dirty_readings["cold_temp_out"], dirty_readings["cold_temp_in"]
        )

    def test_demo_event_study_contains_full_washes_and_measurable_recovery(self) -> None:
        profiles = {profile.tag: profile for profile in demo_event_study_profiles()}
        origin = datetime(2026, 8, 1)

        def value(tag: str, minute_index: int) -> float:
            return synthetic_value(
                profiles[tag],
                minute_index=minute_index,
                timestamp=origin + timedelta(minutes=minute_index),
                seed=741,
            )

        wash_start = 36 * 60
        before = wash_start - 30
        during = wash_start + 10
        after = wash_start + 90
        before_performance = value(DEMO_TAGS["inlet_temperature"], before) - value(
            DEMO_TAGS["outlet_temperature"], before
        )
        after_performance = value(DEMO_TAGS["inlet_temperature"], after) - value(
            DEMO_TAGS["outlet_temperature"], after
        )

        self.assertEqual(value(DEMO_TAGS["wash_signal"], before), 0.0)
        self.assertEqual(value(DEMO_TAGS["wash_signal"], during), 1.0)
        self.assertEqual(value(DEMO_TAGS["wash_signal"], after), 0.0)
        self.assertGreater(after_performance, before_performance + 3.0)
        self.assertGreater(value(DEMO_TAGS["process_flow"], after), 20_000.0)


class SyntheticSnapshotTests(unittest.TestCase):
    def test_synthetic_mode_has_an_explicit_source_label_and_default_path(self) -> None:
        with patch.dict(
            "os.environ",
            {
                SYNTHETIC_TEST_MODE_ENV: "1",
                SNAPSHOT_MODE_ENV: "",
                SNAPSHOT_DB_PATH_ENV: "",
            },
        ):
            source = default_source()

        self.assertEqual(source.path, ROOT / "data" / "synthetic_ip21.duckdb")
        self.assertIn("synthetic", source.label)

    def test_windows_synthetic_wrappers_use_local_lenz_entry_points(self) -> None:
        launcher = (ROOT / "run_lenz_synthetic.bat").read_text(encoding="utf-8")
        generator = (ROOT / "generate_synthetic_data.bat").read_text(encoding="utf-8")
        event_launcher = (ROOT / "run_event_study_synthetic.bat").read_text(encoding="utf-8")
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")

        self.assertIn("LENZ_USE_SYNTHETIC_DATA=1", launcher)
        self.assertIn("run_lenz.bat", launcher)
        self.assertIn("lenz.synthetic_data --force", generator)
        self.assertIn("LENZ_USE_SYNTHETIC_DATA=1", event_launcher)
        self.assertIn("run_event_study.bat", event_launcher)
        self.assertIn('lenz = "lenz.launcher:main"', pyproject)

    def test_explicit_snapshot_never_triggers_demo_generation(self) -> None:
        with patch.dict("os.environ", {SNAPSHOT_MODE_ENV: "1", SNAPSHOT_DB_PATH_ENV: "test.duckdb"}):
            source = default_source()
        self.assertNotEqual(source.path, DEFAULT_SYNTHETIC_DB_PATH)
        with patch("lenz.synthetic_data.generate_synthetic_snapshot") as generate:
            ensure_default_demo(source)
        generate.assert_not_called()

    def test_snapshot_is_queryable_through_the_real_repository(self) -> None:
        start = datetime(2026, 8, 1)
        end = start + timedelta(hours=3)
        profiles = demo_event_study_profiles()
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "synthetic.duckdb"
            summary = generate_synthetic_snapshot(
                output,
                start=start,
                end=end,
                seed=741,
                profiles=profiles,
            )

            self.assertEqual(summary.path, output)
            self.assertEqual(summary.tag_count, len(profiles))
            self.assertGreater(summary.row_count, len(profiles) * 150)
            connection = duckdb.connect(str(output), read_only=True)
            try:
                names = {
                    row[0]
                    for row in connection.execute("SHOW TABLES").fetchall()
                }
                self.assertTrue(
                    {
                        "ip21_history",
                        "ip21_history_rollup_1min",
                        "ip21_history_rollup_5min",
                        "synthetic_dataset_info",
                        "synthetic_events",
                        "tag_manifest",
                    }.issubset(names)
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT value FROM synthetic_dataset_info WHERE key='seed'"
                    ).fetchone()[0],
                    "741",
                )
            finally:
                connection.close()

            source = SourceSpec(
                key="active",
                label="Synthetic historian",
                path=output,
                table="ip21_history_rollup_1min",
                timestamp_column="time_stamp",
                value_column="value",
                has_row_metadata=True,
                units_column="units",
            )
            repository = HistorianRepository(source)
            try:
                first, last, rows = repository.coverage()
                tags = repository.list_tags()
            finally:
                repository.close()

            self.assertEqual((first, last), (start, end))
            self.assertEqual(rows, summary.row_count)
            self.assertEqual(len(tags), len(profiles))
            self.assertIn(DEMO_TAGS["wash_signal"], {tag.tag for tag in tags})

    def test_generation_is_reproducible_for_the_same_seed(self) -> None:
        start = datetime(2026, 8, 1)
        profiles = demo_event_study_profiles()
        with tempfile.TemporaryDirectory() as directory:
            checksums: list[int] = []
            for index in range(2):
                path = Path(directory) / f"synthetic-{index}.duckdb"
                generate_synthetic_snapshot(
                    path,
                    start=start,
                    end=start + timedelta(hours=1),
                    seed=77,
                    profiles=profiles,
                )
                connection = duckdb.connect(str(path), read_only=True)
                try:
                    checksums.append(
                        connection.execute(
                            """
                            SELECT hash(
                                list(
                                    struct_pack(
                                        time_stamp := time_stamp,
                                        tag := tag,
                                        value := value
                                    )
                                    ORDER BY time_stamp, tag, server, map
                                )
                            )
                            FROM ip21_history_rollup_1min
                            """
                        ).fetchone()[0]
                    )
                finally:
                    connection.close()

            self.assertEqual(checksums[0], checksums[1])

    def test_demo_study_configuration_uses_generated_tags(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "synthetic_hx_wash.json"
            write_demo_study_config(path)
            payload = json.loads(path.read_text(encoding="utf-8"))

        required = {
            "inlet_temperature",
            "outlet_temperature",
            "process_flow",
            "wash_signal",
        }
        self.assertTrue(required.issubset(payload["roles"]))
        self.assertEqual(
            payload["roles"]["wash_signal"]["tag"],
            DEMO_TAGS["wash_signal"],
        )
        self.assertEqual(payload["metadata"]["asset_id"], "DEMO-HX-404")
        self.assertEqual(payload["settings"]["service"], "cooling")

    def test_generated_wash_scenario_runs_the_event_study_end_to_end(self) -> None:
        start = datetime(2026, 8, 1)
        end = start + timedelta(days=14) - timedelta(minutes=1)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            database_path = root / "synthetic.duckdb"
            study_path = root / "synthetic_hx_wash.json"
            output_path = root / "study-output"
            generate_synthetic_snapshot(
                database_path,
                start=start,
                end=end,
                seed=741,
                profiles=demo_event_study_profiles(),
            )
            write_demo_study_config(study_path)
            payload = json.loads(study_path.read_text(encoding="utf-8"))
            roles = {
                role: identity_from_dict(identity) if identity else None
                for role, identity in payload["roles"].items()
            }
            source = SourceSpec(
                key="active",
                label="Synthetic historian",
                path=database_path,
                table="ip21_history_rollup_1min",
                timestamp_column="time_stamp",
                value_column="value",
                has_row_metadata=True,
                units_column="units",
            )
            summary = run_analysis(
                source,
                AnalysisRequest(
                    start=start,
                    end=end,
                    settings=settings_from_dict(payload["settings"]),
                    metadata=metadata_from_dict(payload["metadata"]),
                    output_directory=output_path,
                    **roles,
                ),
            )

            self.assertEqual(summary["status"], "threshold_found")
            self.assertEqual(summary["full_washes"], 7)
            self.assertIsNotNone(summary["selected_clean_threshold"])
            self.assertIsNotNone(summary["selected_warning_threshold"])
            self.assertTrue((output_path / "report.html").is_file())
            self.assertTrue((output_path / "DEMO-HX-404_event_study.xlsx").is_file())


if __name__ == "__main__":
    unittest.main()
