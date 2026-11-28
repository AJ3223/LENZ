from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import unittest

from lenz.formulas import (
    FormulaDefinition,
    FormulaVariable,
    PLOT_STYLE_POINTS,
    SeriesStyle,
)
from lenz.models import Condition, TagIdentity
from lenz.tag_analysis.analysis import (
    AnalysisMarker,
    PreprocessCondition,
)
from lenz.tag_analysis.config import (
    SeriesVisibility,
    TagAnalysisConfig,
    config_path_for_name,
    list_tag_analysis_configs,
    load_tag_analysis_config,
    resolve_config_identities,
    save_tag_analysis_config,
)


class TagAnalysisConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.runtime_dir = Path(__file__).with_name(
            "_runtime_tag_analysis_configs"
        )
        self.runtime_dir.mkdir(exist_ok=True)
        for path in self.runtime_dir.glob("*"):
            if path.is_file():
                path.unlink()
        self.temperature = TagIdentity(
            "TEST-TIC-010",
            "TestHistorian",
            "IP_ANALOGMAP",
            description="Outlet temperature",
            units="DEG. F",
        )
        self.pressure = TagIdentity(
            "TEST-PIC-009",
            "TestHistorian",
            "IP_ANALOGMAP",
            description="Reactor pressure",
            units="psig",
        )

    def tearDown(self) -> None:
        for path in self.runtime_dir.glob("*"):
            if path.is_file():
                path.unlink()
        self.runtime_dir.rmdir()

    def _config(self) -> TagAnalysisConfig:
        formula = FormulaDefinition(
            "temperature-offset",
            "Adjusted temperature",
            "temperature - 5",
            "DEG. F",
            (FormulaVariable("temperature", self.temperature),),
            plot_style=PLOT_STYLE_POINTS,
        )
        return TagAnalysisConfig(
            name="Reactor cleaning review",
            start_text="2026-07-01 00:00:00",
            end_text="2026-07-14 23:59:00",
            selected_tags=(self.temperature, self.pressure),
            conditions=(
                Condition(self.pressure, ">=", 100.0),
                Condition(self.pressure, "<=", 180.0),
            ),
            preprocess_conditions=(
                PreprocessCondition(
                    Condition(self.temperature, ">", 250.0),
                    timedelta(minutes=45),
                ),
            ),
            u_value_equipment_ids=("TEST-HX-013",),
            formulas=(formula,),
            markers=(
                AnalysisMarker(
                    "Cleaning event",
                    datetime(2026, 7, 8, 11, 30),
                ),
                AnalysisMarker(
                    "Feed change",
                    datetime(2026, 7, 10, 6, 0),
                    include_in_excel=False,
                ),
            ),
            reference_marker_index=0,
            sample_seconds=9 * 60,
            show_rolling_average=True,
            rolling_average_samples=21,
            connect_discontinuities=True,
            chart_visibility=(("DEG. F", True), ("psig", False)),
            series_visibility=(
                SeriesVisibility(self.temperature, True),
                SeriesVisibility(self.pressure, False),
            ),
            plot_styles=(
                SeriesStyle(self.pressure, PLOT_STYLE_POINTS),
            ),
            saved_at="2026-07-29T12:00:00-05:00",
        )

    def test_round_trip_preserves_complete_analysis_setup(self) -> None:
        path = self.runtime_dir / "cleaning-review.json"
        expected = self._config()

        saved_path = save_tag_analysis_config(path, expected)
        loaded = load_tag_analysis_config(saved_path)

        self.assertEqual(loaded, expected)
        self.assertEqual(
            list(list_tag_analysis_configs(self.runtime_dir)),
            ["Reactor cleaning review"],
        )

    def test_config_without_series_visibility_remains_compatible(self) -> None:
        path = save_tag_analysis_config(
            self.runtime_dir / "legacy.json",
            self._config(),
        )
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.pop("series_visibility")
        path.write_text(json.dumps(payload), encoding="utf-8")

        loaded = load_tag_analysis_config(path)

        self.assertEqual(loaded.series_visibility, ())

    def test_config_without_marker_excel_visibility_includes_markers(self) -> None:
        path = save_tag_analysis_config(
            self.runtime_dir / "legacy-markers.json",
            self._config(),
        )
        payload = json.loads(path.read_text(encoding="utf-8"))
        for marker in payload["markers"]:
            marker.pop("include_in_excel")
        path.write_text(json.dumps(payload), encoding="utf-8")

        loaded = load_tag_analysis_config(path)

        self.assertTrue(all(marker.include_in_excel for marker in loaded.markers))

    def test_invalid_reference_marker_is_rejected(self) -> None:
        source = self._config()
        invalid = TagAnalysisConfig(
            **{
                **source.__dict__,
                "reference_marker_index": 8,
            }
        )

        with self.assertRaisesRegex(ValueError, "reference event"):
            save_tag_analysis_config(
                self.runtime_dir / "invalid.json",
                invalid,
            )

    def test_saved_identities_resolve_to_current_metadata(self) -> None:
        current = TagIdentity(
            self.temperature.tag,
            self.temperature.server,
            self.temperature.map_name,
            description="Current historian description",
            units="degF",
        )

        resolved, missing = resolve_config_identities(
            (self.temperature, self.pressure),
            (current,),
        )

        self.assertEqual(resolved, [current])
        self.assertEqual(missing, [self.pressure])

    def test_config_filename_is_safe_and_uses_requested_directory(self) -> None:
        path = config_path_for_name(
            "Reactor / cleaning: review",
            self.runtime_dir,
        )

        self.assertEqual(
            path,
            self.runtime_dir / "Reactor _ cleaning_ review.json",
        )


if __name__ == "__main__":
    unittest.main()
