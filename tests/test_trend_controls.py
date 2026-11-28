from __future__ import annotations

import unittest

from lenz.trend_controls import (
    trend_interval_label,
    trend_interval_seconds,
)


class TrendIntervalTests(unittest.TestCase):
    def test_custom_intervals_accept_common_duration_formats(self) -> None:
        self.assertEqual(trend_interval_seconds("90 seconds"), 90)
        self.assertEqual(trend_interval_seconds("2.5 minutes"), 150)
        self.assertEqual(trend_interval_seconds("7m"), 7 * 60)
        self.assertEqual(trend_interval_seconds("3 HOURS"), 3 * 60 * 60)
        self.assertEqual(trend_interval_seconds("2 days"), 2 * 24 * 60 * 60)
        self.assertEqual(trend_interval_seconds("420"), 420)

    def test_custom_intervals_get_a_stable_saved_display_label(self) -> None:
        self.assertEqual(trend_interval_label(90), "90 seconds")
        self.assertEqual(trend_interval_label(7 * 60), "7 minutes")
        self.assertEqual(trend_interval_label(3 * 60 * 60), "3 hours")
        self.assertEqual(trend_interval_label(2 * 24 * 60 * 60), "2 days")

    def test_custom_intervals_reject_unsafe_or_ambiguous_values(self) -> None:
        for value in (0, -1, True, 1.5, "half an hour", "366 days"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "1 second through 365 days"):
                    trend_interval_seconds(value)


if __name__ == "__main__":
    unittest.main()
