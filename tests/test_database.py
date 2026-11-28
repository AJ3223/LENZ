from __future__ import annotations

from datetime import datetime, timedelta
import threading
import time
import unittest
from unittest.mock import patch

import duckdb

from lenz.config import MAX_LIVE_QUERY_VALUES, SourceSpec
from lenz.database import (
    HistorianRepository,
    LocalQueryTimeoutError,
    QueryCancelledError,
    _insert_unified_rows,
    filter_history_rows_by_conditions,
)
from lenz.models import (
    CONDITION_MATCH_ALL,
    CONDITION_MATCH_ANY,
    Condition,
    QueryRequest,
    TagIdentity,
)


def live_source() -> SourceSpec:
    return SourceSpec(
        key="live",
        label="Live test",
        path=None,
        table="live_history",
        timestamp_column="time_stamp",
        value_column="value",
        has_row_metadata=True,
        units_column="units",
        kind="live-ip21",
    )


class HistorianRepositoryTests(unittest.TestCase):
    def test_numpy_bulk_insert_preserves_values_and_nulls(self) -> None:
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
        first = datetime(2026, 8, 1, 1, 2, 3)
        second = first + timedelta(minutes=1)
        _insert_unified_rows(
            connection,
            (
                (
                    first,
                    "TAG-A",
                    "12.5",
                    12.5,
                    "DEG. F",
                    "Area 1",
                    "Temperature",
                    "TestHistorian",
                    "IP_ANALOGMAP",
                    first,
                ),
                (
                    second,
                    "TAG-B",
                    "Running",
                    None,
                    "",
                    "Area 2",
                    "State – ready",
                    "TestHistorian",
                    "IP_DISCRETEPVMAP",
                    second,
                ),
            ),
        )

        rows = connection.execute(
            """
            SELECT time_stamp, tag, value_text, value_num, units, area,
                   description, server, map, source_time
            FROM unified_history
            ORDER BY time_stamp
            """
        ).fetchall()

        self.assertEqual(rows[0][0], first)
        self.assertEqual(rows[0][3], 12.5)
        self.assertEqual(rows[1][2], "Running")
        self.assertIsNone(rows[1][3])
        self.assertEqual(rows[1][6], "State – ready")
        connection.close()

    def test_direct_live_condition_filter_matches_all_rules_per_identity(self) -> None:
        output = TagIdentity("OUTPUT", "TestHistorian", "IP_ANALOGMAP")
        flow_a = TagIdentity("FLOW-A", "TestHistorian", "IP_ANALOGMAP")
        flow_b = TagIdentity("FLOW-B", "TestHistorian", "IP_ANALOGMAP")
        timestamps = [datetime(2026, 8, 1, 0, minute) for minute in range(3)]
        rows = []
        for timestamp, value_a, value_b, output_value in (
            (timestamps[0], 10.0, 20.0, 100.0),
            (timestamps[1], 11.0, 21.0, 200.0),
            (timestamps[2], 13.0, 22.0, 300.0),
        ):
            rows.extend(
                (
                    (timestamp, output.tag, output_value, "", "", "", output.server, output.map_name, timestamp),
                    (timestamp, flow_a.tag, value_a, "", "", "", flow_a.server, flow_a.map_name, timestamp),
                    (timestamp, flow_b.tag, value_b, "", "", "", flow_b.server, flow_b.map_name, timestamp),
                )
            )

        filtered = filter_history_rows_by_conditions(
            tuple(reversed(rows)),
            selected_tags=(output,),
            conditions=(
                Condition(flow_a, ">", 10.0),
                Condition(flow_a, "<", 12.0),
                Condition(flow_b, ">=", 21.0),
            ),
            condition_match_mode=CONDITION_MATCH_ALL,
        )

        self.assertEqual(
            filtered,
            [(timestamps[1], "OUTPUT", 200.0, "", "", "", "TestHistorian", "IP_ANALOGMAP", timestamps[1])],
        )

    def test_direct_live_condition_filter_supports_any_mode(self) -> None:
        output = TagIdentity("OUTPUT", "TestHistorian", "IP_ANALOGMAP")
        flow = TagIdentity("FLOW", "TestHistorian", "IP_ANALOGMAP")
        timestamps = [datetime(2026, 8, 1, 0, minute) for minute in range(2)]
        rows = (
            (timestamps[0], output.tag, 100.0, "", "", "", output.server, output.map_name, timestamps[0]),
            (timestamps[0], flow.tag, 5.0, "", "", "", flow.server, flow.map_name, timestamps[0]),
            (timestamps[1], output.tag, 200.0, "", "", "", output.server, output.map_name, timestamps[1]),
            (timestamps[1], flow.tag, 15.0, "", "", "", flow.server, flow.map_name, timestamps[1]),
        )

        filtered = filter_history_rows_by_conditions(
            rows,
            selected_tags=(output,),
            conditions=(Condition(flow, "<", 6.0), Condition(flow, ">", 100.0)),
            condition_match_mode=CONDITION_MATCH_ANY,
        )

        self.assertEqual([row[0] for row in filtered], [timestamps[0]])

    def test_live_workload_limit_rejects_runaway_request(self) -> None:
        repository = HistorianRepository(live_source())
        identities = tuple(
            TagIdentity(
                tag=f"TAG-{index:03d}",
                server="TestHistorian",
                map_name="IP_ANALOGMAP",
            )
            for index in range(500)
        )
        request = QueryRequest(
            selected_tags=identities,
            conditions=(),
            start=datetime(2026, 1, 1),
            end=datetime(2026, 1, 31),
            sample_seconds=60,
        )

        with self.assertRaisesRegex(ValueError, f"{MAX_LIVE_QUERY_VALUES:,}"):
            repository._validate(request)

    def test_combined_output_and_condition_identity_limit(self) -> None:
        repository = HistorianRepository(live_source())
        selected = tuple(
            TagIdentity(
                tag=f"OUTPUT-{index:03d}",
                server="TestHistorian",
                map_name="IP_ANALOGMAP",
            )
            for index in range(500)
        )
        extra = TagIdentity(
            tag="CONDITION-ONLY",
            server="TestHistorian",
            map_name="IP_ANALOGMAP",
        )
        request = QueryRequest(
            selected_tags=selected,
            conditions=(Condition(extra, ">", 0.0),),
            start=datetime(2026, 1, 1),
            end=datetime(2026, 1, 1, 0, 1),
            sample_seconds=60,
        )

        with self.assertRaisesRegex(ValueError, "unique output and condition"):
            repository._validate(request)

    def test_cancelled_repository_stops_before_processing(self) -> None:
        source = SourceSpec(
            key="test",
            label="Test",
            path=None,
            table="history",
            timestamp_column="time_stamp",
            value_column="value",
            has_row_metadata=True,
            units_column="units",
        )
        repository = HistorianRepository(source)
        repository.cancel_active_operation()
        with self.assertRaises(QueryCancelledError):
            repository._check_cancelled()
        repository.begin_operation()
        repository._check_cancelled()

    def test_active_duckdb_query_can_be_cancelled(self) -> None:
        source = SourceSpec(
            key="test",
            label="Test",
            path=None,
            table="history",
            timestamp_column="time_stamp",
            value_column="value",
            has_row_metadata=True,
            units_column="units",
        )
        repository = HistorianRepository(source)
        connection = duckdb.connect(":memory:")
        repository.begin_operation()
        result: list[BaseException | None] = []

        def execute() -> None:
            try:
                repository._fetchone(
                    connection,
                    "SELECT sum(sin(i)) FROM range(10000000000) AS values(i)",
                    [],
                )
            except BaseException as exc:  # captured for the test thread
                result.append(exc)
            else:
                result.append(None)

        worker = threading.Thread(target=execute)
        worker.start()
        time.sleep(0.1)
        repository.cancel_active_operation()
        worker.join(timeout=3)

        self.assertFalse(worker.is_alive())
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], QueryCancelledError)
        connection.close()

    def test_local_query_timeout_interrupts_duckdb(self) -> None:
        source = SourceSpec(
            key="test",
            label="Test",
            path=None,
            table="history",
            timestamp_column="time_stamp",
            value_column="value",
            has_row_metadata=True,
            units_column="units",
        )
        repository = HistorianRepository(source)
        connection = duckdb.connect(":memory:")
        started = time.monotonic()

        with (
            patch("lenz.database.LOCAL_QUERY_TIMEOUT_SECONDS", 1),
            self.assertRaises(LocalQueryTimeoutError),
        ):
            repository._fetchone(
                connection,
                "SELECT sum(sin(i)) FROM range(10000000000) AS values(i)",
                [],
            )

        self.assertLess(time.monotonic() - started, 3)
        connection.close()

    def test_conditioned_query_is_bounded_and_avoids_redundant_sort(self) -> None:
        repository = HistorianRepository(live_source())
        output = TagIdentity(
            tag="OUTPUT",
            server="TestHistorian",
            map_name="IP_ANALOGMAP",
        )
        condition_tag = TagIdentity(
            tag="CONDITION",
            server="TestHistorian",
            map_name="IP_ANALOGMAP",
        )
        start = datetime(2026, 8, 1)
        end = start + timedelta(hours=24)
        request = QueryRequest(
            selected_tags=(output,),
            conditions=(Condition(condition_tag, ">", 50.0),),
            start=start,
            end=end,
            sample_seconds=60,
        )

        unordered_sql, _ = repository.build_query(request, ordered=False)
        ordered_sql, _ = repository.build_query(request)
        self.assertNotIn("ORDER BY r.time_stamp", unordered_sql)
        self.assertIn("ORDER BY r.time_stamp", ordered_sql)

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
        connection.execute(
            """
            INSERT INTO unified_history
            SELECT
                TIMESTAMP '2026-08-01' + i * INTERVAL '1 minute',
                identity.tag,
                CAST(i % 100 AS VARCHAR),
                CAST(i % 100 AS DOUBLE),
                '', '', '', 'TestHistorian', 'IP_ANALOGMAP',
                TIMESTAMP '2026-08-01' + i * INTERVAL '1 minute'
            FROM range(0, 1441) AS points(i)
            CROSS JOIN (VALUES ('OUTPUT'), ('CONDITION')) AS identity(tag)
            """
        )
        repository._unified_connection = connection
        repository._unified_identity_keys = frozenset(
            {output.key, condition_tag.key}
        )
        repository._unified_start = start
        repository._unified_end = end
        repository._unified_import_version = 0
        repository._unified_sample_seconds = 60
        repository.begin_operation()

        summary = repository.summarize(request)
        preview = repository.preview(request, 25)
        chart = repository.chart_rows(request)
        ranges = repository.condition_matching_ranges(request)

        self.assertGreater(summary.result_rows, 0)
        self.assertLessEqual(len(preview), 25)
        self.assertGreater(len(chart), 0)
        self.assertGreater(len(ranges), 0)
        repository.close()


if __name__ == "__main__":
    unittest.main()
