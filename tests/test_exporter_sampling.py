from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from lenz.exporter import (
    FullRangeChartSampler,
    engineering_number_format,
)


class FullRangeChartSamplerTests(unittest.TestCase):
    def test_engineering_axis_formats_are_unit_aware(self) -> None:
        self.assertEqual(engineering_number_format("LBS/HR"), "#,##0")
        self.assertEqual(engineering_number_format("%"), "0.0")
        self.assertEqual(engineering_number_format("DEG. F"), "0.0")
        self.assertEqual(engineering_number_format("psig"), "#,##0.00")

    def test_long_range_keeps_endpoints_and_local_extrema(self) -> None:
        start = datetime(2026, 1, 1)
        end = start + timedelta(minutes=999)
        sampler = FullRangeChartSampler(
            start,
            end,
            series_count=1,
            point_budget=50,
            expected_rows=1_000,
        )
        for index in range(1_000):
            value = float(index % 10)
            if index == 321:
                value = 9_999.0
            elif index == 654:
                value = -9_999.0
            sampler.add(
                wide_sheet_row=index + 2,
                timestamp=start + timedelta(minutes=index),
                values=(value,),
            )

        samples = sampler.samples()
        values = [float(sample.values[0]) for sample in samples]

        self.assertLessEqual(len(samples), 50)
        self.assertEqual(samples[0].timestamp, start)
        self.assertEqual(samples[-1].timestamp, end)
        self.assertIn(9_999.0, values)
        self.assertIn(-9_999.0, values)

    def test_small_ranges_are_not_downsampled(self) -> None:
        start = datetime(2026, 1, 1)
        sampler = FullRangeChartSampler(
            start,
            start + timedelta(minutes=9),
            series_count=3,
            point_budget=500,
            expected_rows=10,
        )
        for index in range(10):
            sampler.add(
                wide_sheet_row=index + 2,
                timestamp=start + timedelta(minutes=index),
                values=(index, index * 2, index * 3),
            )

        self.assertEqual(len(sampler.samples()), 10)

    def test_overestimated_rows_do_not_downsample_an_actual_union_within_budget(self) -> None:
        start = datetime(2026, 1, 1)
        sampler = FullRangeChartSampler(
            start,
            start + timedelta(minutes=399),
            series_count=1,
            point_budget=500,
            expected_rows=800,
        )
        for index in range(400):
            sampler.add(
                wide_sheet_row=index + 2,
                timestamp=start + timedelta(minutes=index),
                values=(float(index),),
            )

        samples = sampler.samples()

        self.assertTrue(sampler.keep_all)
        self.assertEqual(len(samples), 400)
        self.assertEqual(samples[0].timestamp, start)
        self.assertEqual(samples[-1].timestamp, start + timedelta(minutes=399))

    def test_first_nonzero_baseline_survives_long_range_sampling(self) -> None:
        start = datetime(2026, 1, 1)
        end = start + timedelta(minutes=199)
        sampler = FullRangeChartSampler(
            start,
            end,
            series_count=1,
            point_budget=30,
            expected_rows=200,
        )
        for index in range(200):
            value = 0.0 if index == 0 else (5.0 if index == 1 else 10.0)
            sampler.add(
                wide_sheet_row=index + 2,
                timestamp=start + timedelta(minutes=index),
                values=(value,),
            )

        samples = sampler.samples()

        self.assertEqual(float(samples[0].values[0]), 0.0)
        self.assertEqual(float(samples[1].values[0]), 5.0)


if __name__ == "__main__":
    unittest.main()
