from __future__ import annotations

import unittest
from pathlib import Path

from lenz.event_study.analysis import (
    _candidate_values,
    _descriptive_statistics,
    _temperature_band_rows,
)
from lenz.event_study.report import write_html_report


class EventStudyTests(unittest.TestCase):
    def test_candidate_values_include_both_configured_ends(self):
        self.assertEqual(_candidate_values(8, 10, 1), [8, 9, 10])

    def test_detailed_statistics_and_temperature_bands_are_auditable(self):
        statistics = _descriptive_statistics([3.0, 1.0, 2.0, 4.0])
        self.assertEqual(statistics["count"], 4)
        self.assertEqual(statistics["average"], 2.5)
        self.assertEqual(statistics["median"], 2.5)
        self.assertEqual(statistics["minimum"], 1.0)
        self.assertEqual(statistics["maximum"], 4.0)
        bands = _temperature_band_rows(
            [
                {"performance_before": 10.2, "performance_recovery": 2.0},
                {"performance_before": 10.8, "performance_recovery": 4.0},
                {"performance_before": 11.1, "performance_recovery": -1.0},
            ],
            1.0,
        )
        self.assertEqual(bands[0]["wash_count"], 2)
        self.assertEqual(bands[0]["median_recovery"], 3.0)
        self.assertEqual(bands[1]["minimum_recovery"], -1.0)

    def test_engineer_report_labels_thresholds_as_candidates(self):
        output = Path(__file__).parent / "_runtime_report"
        output.mkdir(exist_ok=True)
        try:
            summary = {
                "status": "threshold_found",
                "source": "Test source",
                "start": "2026-01-01",
                "end": "2026-01-02",
                "full_washes": 10,
                "selected_clean_threshold": 11,
                "selected_warning_threshold": 14,
                "median_warning_lead_hours": 2.1,
                "selected_clean_evidence": {
                    "washes_below": 5,
                    "median_recovery_below": 2.5,
                    "pct_useful_recovery_below": 80,
                    "washes_at_or_above": 5,
                    "median_recovery_at_or_above": 0.2,
                },
                "metadata": {
                    "asset_id": "HX-1",
                    "study_name": "Test",
                    "process_purpose": "",
                    "consequence_of_degradation": "",
                    "operating_note": "",
                    "analyst_note": "",
                },
                "settings": {
                    "service": "heating",
                    "minimum_process_flow": 100,
                    "demand_operator": ">=",
                    "demand_value": None,
                    "full_wash_minutes": 10,
                    "persistence_minutes": 15,
                    "meaningful_recovery": 1,
                },
                "tags": {
                    "outlet_temperature": {
                        "tag": "T-OUT",
                        "server": "S",
                        "map": "PV",
                        "units": "degF",
                    }
                },
            }
            report = write_html_report(
                output,
                summary,
                recovery_rows=[
                    {"performance_before": 10, "performance_recovery": 2.5}
                ],
                timing_rows=[{"cycle_id": 1, "warning_lead_hours": 2.1}],
                data_quality_rows=[
                    {"check": "Valid for analysis", "rows": 100, "percent_of_rows": 80}
                ],
            )
            text = report.read_text(encoding="utf-8")
            self.assertIn("engineering-review candidate", text)
            self.assertIn("A candidate is not an approved operating limit", text)
            self.assertIn("invalid_reason", text)
            self.assertIn("Why these setpoint candidates were selected", text)
            self.assertIn("How quickly did performance degrade", text)
        finally:
            for path in output.iterdir():
                path.unlink()
            output.rmdir()


if __name__ == "__main__":
    unittest.main()
