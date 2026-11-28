from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta

import duckdb

from lenz.database import _insert_unified_rows


class UnifiedHistoryBulkLoadTests(unittest.TestCase):
    def test_native_bulk_load_preserves_normalized_live_rows(self):
        connection = duckdb.connect(":memory:")
        connection.execute(
            """
            CREATE TABLE unified_history (
                time_stamp TIMESTAMP,
                tag VARCHAR,
                value_text VARCHAR,
                value_num DOUBLE,
                units VARCHAR,
                area VARCHAR,
                description VARCHAR,
                server VARCHAR,
                map VARCHAR,
                source_time TIMESTAMP
            )
            """
        )
        start = datetime(2026, 7, 29, 7, 0)
        rows = [
            (
                start + timedelta(minutes=index),
                "FLOW",
                str(index),
                float(index),
                "LBS/HR",
                "A",
                "Flow",
                "TestHistorian",
                "UNIQ_ANALOGPVMAP",
                start + timedelta(minutes=index, seconds=10),
            )
            for index in range(5_000)
        ]
        rows.append(
            (
                start,
                "STATUS",
                "RUNNING",
                None,
                "",
                "A",
                "Status",
                "TestHistorian",
                "IP_TEXTMAP",
                start,
            )
        )

        _insert_unified_rows(connection, rows)

        count, numeric_count, text_value = connection.execute(
            """
            SELECT
                count(*),
                count(value_num),
                max(value_text) FILTER (WHERE tag = 'STATUS')
            FROM unified_history
            """
        ).fetchone()
        self.assertEqual(count, 5_001)
        self.assertEqual(numeric_count, 5_000)
        self.assertEqual(text_value, "RUNNING")
        self.assertIsNone(sys.modules.get("pyarrow"))
        connection.close()


if __name__ == "__main__":
    unittest.main()
