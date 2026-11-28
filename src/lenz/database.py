from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import math
import threading
from typing import Callable, Iterator, Sequence

import duckdb
import numpy as np

from .config import (
    LIVE_SAMPLE_SECONDS,
    LOCAL_QUERY_TIMEOUT_SECONDS,
    MAX_CHART_POINTS_PER_SERIES,
    MAX_CHART_PREVIEW_POINTS,
    MAX_CONDITIONS,
    MAX_LIVE_QUERY_VALUES,
    MAX_SELECTED_TAGS,
    MIN_CHART_POINTS_PER_SERIES,
    SourceSpec,
)
from .models import (
    CONDITION_MATCH_ANY,
    Condition,
    QueryRequest,
    QuerySummary,
    TagIdentity,
    TransientImport,
    historian_map_is_discrete,
    historian_map_is_numeric,
    normalize_condition_match_mode,
)
from .trend_controls import trend_interval_seconds


ALLOWED_OPERATORS = {">", ">=", "<", "<=", "=", "!=", "<>"}
OUTPUT_COLUMNS = (
    "time_stamp",
    "tag",
    "value",
    "units",
    "area",
    "description",
    "server",
    "map",
    "source_time",
)
_UNIFIED_BATCH_SIZE = 100_000


class QueryCancelledError(RuntimeError):
    """Raised when a user cancels an active LENZ query."""


class LocalQueryTimeoutError(TimeoutError):
    """Raised when local DuckDB processing exceeds its production bound."""


def _condition_matches(value: object, condition: Condition) -> bool:
    try:
        numeric_value = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return False
    if not math.isfinite(numeric_value):
        return False
    if condition.operator == ">":
        return numeric_value > condition.value
    if condition.operator == ">=":
        return numeric_value >= condition.value
    if condition.operator == "<":
        return numeric_value < condition.value
    if condition.operator == "<=":
        return numeric_value <= condition.value
    if condition.operator == "=":
        return numeric_value == condition.value
    if condition.operator in {"!=", "<>"}:
        return numeric_value != condition.value
    raise ValueError(f"Unsupported operator: {condition.operator}")


def filter_history_rows_by_conditions(
    rows: Sequence[Sequence[object]],
    *,
    selected_tags: Sequence[TagIdentity],
    conditions: Sequence[Condition],
    condition_match_mode: str,
) -> list[tuple[object, ...]]:
    """Apply same-time numeric conditions without copying live rows into DuckDB."""
    selected_keys = {identity.key for identity in selected_tags}
    mode = normalize_condition_match_mode(condition_match_mode)
    normalized_rows = [tuple(row) for row in rows]
    if not conditions:
        filtered = [
            row
            for row in normalized_rows
            if (str(row[6]), str(row[7]), str(row[1])) in selected_keys
        ]
    else:
        rules_by_identity: dict[tuple[str, str, str], list[Condition]] = {}
        for condition in conditions:
            rules_by_identity.setdefault(condition.identity.key, []).append(condition)

        eligible_times: set[object] = set()
        matching_identities: dict[object, set[tuple[str, str, str]]] = {}
        for row in normalized_rows:
            identity_key = (str(row[6]), str(row[7]), str(row[1]))
            rules = rules_by_identity.get(identity_key)
            if not rules:
                continue
            if mode == CONDITION_MATCH_ANY:
                if any(_condition_matches(row[2], rule) for rule in rules):
                    eligible_times.add(row[0])
            elif all(_condition_matches(row[2], rule) for rule in rules):
                matching_identities.setdefault(row[0], set()).add(identity_key)

        if mode != CONDITION_MATCH_ANY:
            required_identities = set(rules_by_identity)
            eligible_times = {
                timestamp
                for timestamp, identities in matching_identities.items()
                if identities.issuperset(required_identities)
            }

        filtered = [
            row
            for row in normalized_rows
            if row[0] in eligible_times
            and (str(row[6]), str(row[7]), str(row[1])) in selected_keys
        ]

    filtered.sort(
        key=lambda row: (
            row[0],
            str(row[1]),
            str(row[6]),
            str(row[7]),
            str(row[8] if len(row) > 8 else row[0]),
            str(row[2]),
        )
    )
    return filtered


def _insert_unified_rows(
    connection: duckdb.DuckDBPyConnection,
    rows: Sequence[tuple[object, ...]],
) -> None:
    """Bulk-load normalized rows without loading native Arrow into the GUI process."""
    if not rows:
        return
    expected_columns = 10
    if any(len(row) != expected_columns for row in rows):
        raise ValueError(
            f"Unified history rows must contain {expected_columns} values."
        )
    view_name = "_lenz_unified_batch"
    columns = {
        "time_stamp": np.asarray(
            [row[0] for row in rows],
            dtype="datetime64[us]",
        ),
        "tag": np.asarray([str(row[1] or "") for row in rows]),
        "value_text": np.asarray([str(row[2] or "") for row in rows]),
        "value_num": np.asarray(
            [np.nan if row[3] is None else float(row[3]) for row in rows],
            dtype=np.float64,
        ),
        "units": np.asarray([str(row[4] or "") for row in rows]),
        "area": np.asarray([str(row[5] or "") for row in rows]),
        "description": np.asarray([str(row[6] or "") for row in rows]),
        "server": np.asarray([str(row[7] or "") for row in rows]),
        "map": np.asarray([str(row[8] or "") for row in rows]),
        "source_time": np.asarray(
            [row[9] for row in rows],
            dtype="datetime64[us]",
        ),
    }
    connection.register(view_name, columns)
    try:
        connection.execute(
            f"""
            INSERT INTO unified_history
            SELECT time_stamp, tag, value_text, value_num, units, area,
                   description, server, map, source_time
            FROM {view_name}
            """
        )
    finally:
        connection.unregister(view_name)


def _safe_identifier(value: str) -> str:
    if not value.replace("_", "").isalnum() or value[0].isdigit():
        raise ValueError(f"Unsafe database identifier: {value!r}")
    return f'"{value}"'


def _identity_clause(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return f"({prefix}server = ? AND {prefix}map = ? AND {prefix}tag = ?)"


def _identity_params(identity: TagIdentity) -> list[object]:
    return [identity.server, identity.map_name, identity.tag]


class HistorianRepository:
    def __init__(self, source: SourceSpec):
        self.source = source
        self._imports: tuple[TransientImport, ...] = ()
        self._import_version = 0
        self._unified_signature: tuple[object, ...] | None = None
        self._unified_connection: duckdb.DuckDBPyConnection | None = None
        self._unified_identity_keys: frozenset[tuple[str, str, str]] = frozenset()
        self._unified_start: datetime | None = None
        self._unified_end: datetime | None = None
        self._unified_import_version: int | None = None
        self._unified_sample_seconds: int | None = None
        self._cancel_event = threading.Event()
        self._active_connection: duckdb.DuckDBPyConnection | None = None
        self._active_connection_lock = threading.Lock()

    @property
    def is_live(self) -> bool:
        return self.source.kind == "live-ip21"

    def set_imports(self, imports: Sequence[TransientImport]) -> None:
        self._imports = tuple(imports)
        self._import_version += 1
        self._clear_unified_cache()

    def close(self) -> None:
        self.cancel_active_operation()
        self._clear_unified_cache()

    def begin_operation(self) -> None:
        """Prepare this repository for one foreground user operation."""
        self._cancel_event.clear()

    def cancel_active_operation(self) -> None:
        """Cooperatively cancel history loading or local DuckDB processing."""
        self._cancel_event.set()
        with self._active_connection_lock:
            connection = self._active_connection
        if connection is not None:
            try:
                connection.interrupt()
            except (AttributeError, duckdb.Error):
                pass
        if self.is_live:
            from .live_ip21 import cancel_pending_history_reads

            threading.Thread(
                target=cancel_pending_history_reads,
                name="lenz-cancel-live-history",
                daemon=True,
            ).start()

    def _check_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise QueryCancelledError("The LENZ query was cancelled.")

    def check_cancelled(self) -> None:
        """Raise when the active foreground operation was cancelled."""
        self._check_cancelled()

    def validate(self, request: QueryRequest) -> None:
        """Validate a request without starting historian or local processing."""
        self._validate(request)

    def _estimated_live_values(self, request: QueryRequest) -> int:
        if not self.is_live:
            return 0
        identities = {
            identity.key
            for identity in (
                *request.selected_tags,
                *(condition.identity for condition in request.conditions),
            )
            if identity.source_kind == "historian"
        }
        if not identities:
            return 0
        duration_seconds = max(0.0, (request.end - request.start).total_seconds())
        samples_per_identity = int(duration_seconds // request.sample_seconds) + 1
        return len(identities) * samples_per_identity

    @contextmanager
    def _bounded_query(
        self,
        connection: duckdb.DuckDBPyConnection,
    ) -> Iterator[threading.Event]:
        """Expose cancellation and interrupt unexpectedly expensive local SQL."""
        self._check_cancelled()
        timed_out = threading.Event()

        def interrupt() -> None:
            timed_out.set()
            try:
                connection.interrupt()
            except (AttributeError, duckdb.Error):
                pass

        timeout_seconds = int(LOCAL_QUERY_TIMEOUT_SECONDS)
        timer = (
            threading.Timer(timeout_seconds, interrupt)
            if timeout_seconds > 0
            else None
        )
        if timer is not None:
            timer.daemon = True
        with self._active_connection_lock:
            self._active_connection = connection
        if timer is not None:
            timer.start()
        try:
            yield timed_out
            if self._cancel_event.is_set():
                raise QueryCancelledError(
                    "The LENZ query was cancelled."
                )
            if timed_out.is_set():
                raise LocalQueryTimeoutError(
                    "Local historian processing exceeded "
                    f"{LOCAL_QUERY_TIMEOUT_SECONDS} seconds. Narrow the date "
                    "range, select fewer values, or use a longer trend interval."
                )
        except duckdb.Error as exc:
            if self._cancel_event.is_set():
                raise QueryCancelledError(
                    "The LENZ query was cancelled."
                ) from exc
            if timed_out.is_set():
                raise LocalQueryTimeoutError(
                    "Local historian processing exceeded "
                    f"{LOCAL_QUERY_TIMEOUT_SECONDS} seconds. Narrow the date "
                    "range, select fewer values, or use a longer trend interval."
                ) from exc
            raise
        finally:
            if timer is not None:
                timer.cancel()
            with self._active_connection_lock:
                if self._active_connection is connection:
                    self._active_connection = None

    def _fetchone(
        self,
        connection: duckdb.DuckDBPyConnection,
        sql: str,
        params: Sequence[object],
    ) -> tuple[object, ...]:
        with self._bounded_query(connection):
            row = connection.execute(sql, params).fetchone()
        if row is None:
            raise RuntimeError("The local historian query returned no result.")
        return row

    def _fetchall(
        self,
        connection: duckdb.DuckDBPyConnection,
        sql: str,
        params: Sequence[object],
    ) -> list[tuple[object, ...]]:
        with self._bounded_query(connection):
            return connection.execute(sql, params).fetchall()

    def _clear_unified_cache(self) -> None:
        if self._unified_connection is not None:
            try:
                self._unified_connection.close()
            except duckdb.Error:
                # Cancellation may race the worker that owns this connection.
                # The worker will release it as it unwinds.
                pass
        self._unified_connection = None
        self._unified_signature = None
        self._unified_identity_keys = frozenset()
        self._unified_start = None
        self._unified_end = None
        self._unified_import_version = None
        self._unified_sample_seconds = None

    def _uses_unified_history(self, request: QueryRequest) -> bool:
        identities = (
            *request.selected_tags,
            *(condition.identity for condition in request.conditions),
        )
        return request.sample_seconds != LIVE_SAMPLE_SECONDS or self.is_live or any(
            identity.source_kind != "historian" for identity in identities
        )

    @contextmanager
    def connect(self) -> Iterator[duckdb.DuckDBPyConnection]:
        if self.source.path is None or not self.source.path.exists():
            raise FileNotFoundError(f"Historian database not found: {self.source.path}")
        connection = duckdb.connect(str(self.source.path), read_only=True)
        try:
            connection.execute("SET threads TO 4")
            connection.execute("SET preserve_insertion_order = false")
            yield connection
        finally:
            connection.close()

    def coverage(self) -> tuple[datetime | None, datetime | None, int]:
        if self.is_live:
            from .live_ip21 import status

            # Aspen Process Data workers live inside each Python process. The
            # shared validation cache proves historian health, but it cannot
            # warm a newly launched child process, so always start that local
            # warm-up here.
            status()
            end = datetime.now().replace(microsecond=0)
            return end - timedelta(hours=24), end, 0
        ts = _safe_identifier(self.source.timestamp_column)
        table = _safe_identifier(self.source.table)
        with self.connect() as connection:
            row = connection.execute(
                f"SELECT min({ts}), max({ts}), count(*) FROM {table}"
            ).fetchone()
        return row[0], row[1], int(row[2])

    def list_tags(self) -> list[TagIdentity]:
        if self.is_live:
            from .live_ip21 import list_tags

            return list_tags()
        table = _safe_identifier(self.source.table)
        if self.source.has_row_metadata:
            catalog_source = "ip21_history_rollup_5min" if self.source.key == "active" else table
            sql = f"""
                SELECT tag, server, map,
                       coalesce(arg_max(area, {self.source.timestamp_column}), ''),
                       coalesce(arg_max(description, {self.source.timestamp_column}), ''),
                       coalesce(arg_max(units, {self.source.timestamp_column}), '')
                FROM {catalog_source}
                GROUP BY tag, server, map
                ORDER BY tag, server, map
            """
        else:
            sql = """
                SELECT h.tag, h.server, h.map,
                       coalesce(max(m.area), ''),
                       coalesce(max(m.description), ''),
                       ''
                FROM (SELECT DISTINCT tag, server, map FROM ip21_history) h
                LEFT JOIN tag_manifest m USING (tag, server, map)
                GROUP BY h.tag, h.server, h.map
                ORDER BY h.tag, h.server, h.map
            """
        with self.connect() as connection:
            rows = connection.execute(sql).fetchall()
        return [
            TagIdentity(
                tag=str(row[0]),
                server=str(row[1]),
                map_name=str(row[2]),
                area=str(row[3] or ""),
                description=str(row[4] or ""),
                units=str(row[5] or ""),
                numeric=historian_map_is_numeric(str(row[2] or "")),
            )
            for row in rows
        ]

    def _validate(self, request: QueryRequest) -> None:
        if not request.selected_tags:
            raise ValueError("Select at least one output tag.")
        if len(request.selected_tags) > MAX_SELECTED_TAGS:
            raise ValueError(f"At most {MAX_SELECTED_TAGS} output tags may be selected.")
        if len(request.conditions) > MAX_CONDITIONS:
            raise ValueError(f"At most {MAX_CONDITIONS} conditions may be used.")
        normalize_condition_match_mode(request.condition_match_mode)
        if request.start > request.end:
            raise ValueError("The start date must be before the end date.")
        trend_interval_seconds(request.sample_seconds)
        if request.start.utcoffset() is not None or request.end.utcoffset() is not None:
            raise ValueError(
                "Use plant-local date/times without a timezone offset."
            )
        selected_keys = [identity.key for identity in request.selected_tags]
        if len(selected_keys) != len(set(selected_keys)):
            raise ValueError("Each output tag may be selected only once.")
        involved_keys = {
            identity.key
            for identity in (
                *request.selected_tags,
                *(condition.identity for condition in request.conditions),
            )
        }
        if len(involved_keys) > MAX_SELECTED_TAGS:
            raise ValueError(
                "A live request may involve at most "
                f"{MAX_SELECTED_TAGS} unique output and condition identities."
            )
        for condition in request.conditions:
            if condition.operator not in ALLOWED_OPERATORS:
                raise ValueError(f"Unsupported operator: {condition.operator}")
            if not condition.identity.numeric:
                raise ValueError(
                    "Conditions require numeric tags or imported fields."
                )
            if not math.isfinite(condition.value):
                raise ValueError("Condition values must be finite numbers.")
        estimated_values = self._estimated_live_values(request)
        if estimated_values > MAX_LIVE_QUERY_VALUES:
            raise ValueError(
                "This live request could load approximately "
                f"{estimated_values:,} values; the workstation safety limit is "
                f"{MAX_LIVE_QUERY_VALUES:,}. Narrow the date range, select fewer "
                "values, or use a longer trend interval."
            )

    def build_query(
        self,
        request: QueryRequest,
        *,
        count_only: bool = False,
        limit: int | None = None,
        ordered: bool = True,
    ) -> tuple[str, list[object]]:
        self._validate(request)
        if self._uses_unified_history(request):
            return self._build_unified_query(
                request,
                count_only=count_only,
                limit=limit,
                ordered=ordered,
            )
        table = _safe_identifier(self.source.table)
        ts = _safe_identifier(self.source.timestamp_column)
        value = _safe_identifier(self.source.value_column)

        identities: list[TagIdentity] = []
        seen: set[tuple[str, str, str]] = set()
        for identity in (*request.selected_tags, *(c.identity for c in request.conditions)):
            if identity.key not in seen:
                identities.append(identity)
                seen.add(identity.key)

        involved_values = ", ".join("(?, ?, ?)" for _ in identities)
        involved_params: list[object] = []
        for identity in identities:
            involved_params.extend(_identity_params(identity))

        selected_values = ", ".join("(?, ?, ?)" for _ in request.selected_tags)
        selected_params: list[object] = []
        for identity in request.selected_tags:
            selected_params.extend(_identity_params(identity))

        if self.source.has_row_metadata:
            metadata_sql = "coalesce(h.units, '') AS units, coalesce(h.area, '') AS area, coalesce(h.description, '') AS description"
        else:
            metadata_sql = "'' AS units, coalesce(h.area, '') AS area, '' AS description"

        condition_params: list[object] = []
        if request.conditions:
            rule_values = ", ".join("(?, ?, ?, ?, ?, ?)" for _ in request.conditions)
            for index, condition in enumerate(request.conditions):
                condition_params.append(index)
                condition_params.extend(_identity_params(condition.identity))
                condition_params.extend((condition.operator, condition.value))
            if (
                normalize_condition_match_mode(request.condition_match_mode)
                == CONDITION_MATCH_ANY
            ):
                rules_sql = f"""
                    , condition_rules(condition_id, server, map, tag, operator, threshold) AS (
                        VALUES {rule_values}
                    )
                """
                eligible_sql = """
                    , eligible_times AS (
                        SELECT DISTINCT r.time_stamp
                        FROM relevant r
                        JOIN condition_rules c USING (server, map, tag)
                        WHERE r.value IS NOT NULL
                          AND CASE c.operator
                            WHEN '>'  THEN r.value > c.threshold
                            WHEN '>=' THEN r.value >= c.threshold
                            WHEN '<'  THEN r.value < c.threshold
                            WHEN '<=' THEN r.value <= c.threshold
                            WHEN '='  THEN r.value = c.threshold
                            WHEN '!=' THEN r.value != c.threshold
                            WHEN '<>' THEN r.value <> c.threshold
                            ELSE false
                          END
                    )
                """
            else:
                rules_sql = f"""
                    , condition_rules(condition_id, server, map, tag, operator, threshold) AS (
                        VALUES {rule_values}
                    )
                    , condition_rule_counts AS (
                        SELECT server, map, tag, count(*) AS required_conditions
                        FROM condition_rules
                        GROUP BY server, map, tag
                    )
                """
                eligible_sql = """
                    , eligible_condition_values AS (
                        SELECT r.time_stamp, r.server, r.map, r.tag, r.value
                        FROM relevant r
                        JOIN condition_rules c USING (server, map, tag)
                        JOIN condition_rule_counts rc USING (server, map, tag)
                        WHERE r.value IS NOT NULL
                          AND CASE c.operator
                            WHEN '>'  THEN r.value > c.threshold
                            WHEN '>=' THEN r.value >= c.threshold
                            WHEN '<'  THEN r.value < c.threshold
                            WHEN '<=' THEN r.value <= c.threshold
                            WHEN '='  THEN r.value = c.threshold
                            WHEN '!=' THEN r.value != c.threshold
                            WHEN '<>' THEN r.value <> c.threshold
                            ELSE false
                          END
                        GROUP BY r.time_stamp, r.server, r.map, r.tag, r.value
                        HAVING count(DISTINCT c.condition_id)
                               = max(rc.required_conditions)
                    )
                    , eligible_condition_identities AS (
                        SELECT DISTINCT time_stamp, server, map, tag
                        FROM eligible_condition_values
                    )
                    , eligible_times AS (
                        SELECT time_stamp
                        FROM eligible_condition_identities
                        GROUP BY time_stamp
                        HAVING count(*) = (
                            SELECT count(*) FROM condition_rule_counts
                        )
                    )
                """
            eligible_join = "JOIN eligible_times e USING (time_stamp)"
        else:
            rules_sql = ""
            eligible_sql = ""
            eligible_join = ""

        cte = f"""
            WITH involved_tags(server, map, tag) AS (
                VALUES {involved_values}
            ),
            selected_tags(server, map, tag) AS (
                VALUES {selected_values}
            )
            {rules_sql}
            , relevant AS MATERIALIZED (
                SELECT h.{ts} AS time_stamp, h.tag, h.{value} AS value,
                       {metadata_sql}, h.server, h.map
                FROM {table} h
                JOIN involved_tags i USING (server, map, tag)
                WHERE {ts} >= ? AND {ts} <= ?
            )
            {eligible_sql}
        """
        filtered = f"""
            FROM relevant r
            JOIN selected_tags s USING (server, map, tag)
            {eligible_join}
        """
        params = (
            involved_params
            + selected_params
            + condition_params
            + [request.start, request.end]
        )

        if count_only:
            sql = cte + f"""
                SELECT count(*) AS result_rows, count(DISTINCT r.time_stamp) AS matching_timestamps
                {filtered}
            """
        else:
            sql = cte + f"""
                SELECT r.time_stamp, r.tag, r.value, r.units, r.area,
                       r.description, r.server, r.map,
                       r.time_stamp AS source_time
                {filtered}
            """
            if ordered:
                sql += " ORDER BY r.time_stamp, r.tag, r.server, r.map, r.value"
            if limit is not None:
                if limit < 1:
                    raise ValueError("Limit must be positive.")
                sql += f" LIMIT {int(limit)}"
        return sql, params

    def _build_unified_query(
        self,
        request: QueryRequest,
        *,
        count_only: bool,
        limit: int | None,
        ordered: bool = True,
    ) -> tuple[str, list[object]]:
        identities: list[TagIdentity] = []
        seen: set[tuple[str, str, str]] = set()
        for identity in (*request.selected_tags, *(item.identity for item in request.conditions)):
            if identity.key not in seen:
                identities.append(identity)
                seen.add(identity.key)
        involved_values = ", ".join("(?, ?, ?, ?, ?)" for _ in identities)
        involved_params: list[object] = []
        for identity in identities:
            involved_params.extend(_identity_params(identity))
            involved_params.extend(
                (
                    bool(identity.numeric),
                    historian_map_is_discrete(identity.map_name),
                )
            )
        selected_values = ", ".join("(?, ?, ?)" for _ in request.selected_tags)
        selected_params: list[object] = []
        for identity in request.selected_tags:
            selected_params.extend(_identity_params(identity))

        condition_params: list[object] = []
        if request.conditions:
            rule_values = ", ".join("(?, ?, ?, ?, ?, ?)" for _ in request.conditions)
            for index, condition in enumerate(request.conditions):
                condition_params.append(index)
                condition_params.extend(_identity_params(condition.identity))
                condition_params.extend((condition.operator, condition.value))
            if (
                normalize_condition_match_mode(request.condition_match_mode)
                == CONDITION_MATCH_ANY
            ):
                rules_sql = f"""
                    , condition_rules(condition_id, server, map, tag, operator, threshold) AS (
                        VALUES {rule_values}
                    )
                """
                eligible_sql = """
                    , eligible_times AS (
                        SELECT DISTINCT r.time_stamp
                        FROM relevant r
                        JOIN condition_rules c USING (server, map, tag)
                        WHERE r.value_num IS NOT NULL
                          AND CASE c.operator
                            WHEN '>'  THEN r.value_num > c.threshold
                            WHEN '>=' THEN r.value_num >= c.threshold
                            WHEN '<'  THEN r.value_num < c.threshold
                            WHEN '<=' THEN r.value_num <= c.threshold
                            WHEN '='  THEN r.value_num = c.threshold
                            WHEN '!=' THEN r.value_num != c.threshold
                            WHEN '<>' THEN r.value_num <> c.threshold
                            ELSE false
                          END
                    )
                """
            else:
                rules_sql = f"""
                    , condition_rules(condition_id, server, map, tag, operator, threshold) AS (
                        VALUES {rule_values}
                    )
                    , condition_rule_counts AS (
                        SELECT server, map, tag, count(*) AS required_conditions
                        FROM condition_rules
                        GROUP BY server, map, tag
                    )
                """
                eligible_sql = """
                    , eligible_condition_values AS (
                        SELECT r.time_stamp, r.server, r.map, r.tag, r.value_num
                        FROM relevant r
                        JOIN condition_rules c USING (server, map, tag)
                        JOIN condition_rule_counts rc USING (server, map, tag)
                        WHERE r.value_num IS NOT NULL
                          AND CASE c.operator
                            WHEN '>'  THEN r.value_num > c.threshold
                            WHEN '>=' THEN r.value_num >= c.threshold
                            WHEN '<'  THEN r.value_num < c.threshold
                            WHEN '<=' THEN r.value_num <= c.threshold
                            WHEN '='  THEN r.value_num = c.threshold
                            WHEN '!=' THEN r.value_num != c.threshold
                            WHEN '<>' THEN r.value_num <> c.threshold
                            ELSE false
                          END
                        GROUP BY r.time_stamp, r.server, r.map, r.tag, r.value_num
                        HAVING count(DISTINCT c.condition_id)
                               = max(rc.required_conditions)
                    )
                    , eligible_condition_identities AS (
                        SELECT DISTINCT time_stamp, server, map, tag
                        FROM eligible_condition_values
                    )
                    , eligible_times AS (
                        SELECT time_stamp
                        FROM eligible_condition_identities
                        GROUP BY time_stamp
                        HAVING count(*) = (
                            SELECT count(*) FROM condition_rule_counts
                        )
                    )
                """
            eligible_join = "JOIN eligible_times e USING (time_stamp)"
        else:
            rules_sql = ""
            eligible_sql = ""
            eligible_join = ""

        interval_seconds = trend_interval_seconds(request.sample_seconds)
        raw_relevant_sql = """
                SELECT h.time_stamp, h.tag, h.value_text AS value,
                       h.value_num, h.units, h.area, h.description,
                       h.server, h.map, h.source_time,
                       i.is_numeric, i.is_discrete
                FROM unified_history h
                JOIN involved_tags i USING (server, map, tag)
                WHERE h.time_stamp >= ? AND h.time_stamp <= ?
        """
        if interval_seconds == LIVE_SAMPLE_SECONDS:
            relevant_sql = raw_relevant_sql
        else:
            relevant_sql = f"""
                WITH raw_relevant AS (
                    {raw_relevant_sql}
                ), aggregated AS (
                    SELECT
                        time_bucket(
                            INTERVAL '{interval_seconds} seconds',
                            time_stamp
                        ) AS time_stamp,
                        tag,
                        CASE
                            WHEN bool_or(is_numeric) THEN
                                CASE
                                    WHEN bool_or(is_discrete) THEN
                                        arg_max(value_num, time_stamp)
                                    ELSE avg(value_num)
                                END
                            ELSE NULL
                        END AS value_num,
                        arg_max(value, time_stamp) AS last_value_text,
                        arg_max(units, time_stamp) AS units,
                        arg_max(area, time_stamp) AS area,
                        arg_max(description, time_stamp) AS description,
                        server,
                        map,
                        max(source_time) AS source_time,
                        bool_or(is_numeric) AS is_numeric,
                        bool_or(is_discrete) AS is_discrete
                    FROM raw_relevant
                    GROUP BY 1, tag, server, map
                )
                SELECT time_stamp, tag,
                       CASE
                           WHEN is_numeric AND value_num IS NOT NULL
                           THEN printf('%.15g', value_num)
                           ELSE last_value_text
                       END AS value,
                       value_num, units, area, description, server, map,
                       source_time, is_numeric, is_discrete
                FROM aggregated
            """
        sql = f"""
            WITH involved_tags(server, map, tag, is_numeric, is_discrete) AS (
                VALUES {involved_values}
            ),
            selected_tags(server, map, tag) AS (
                VALUES {selected_values}
            )
            {rules_sql}
            , relevant AS MATERIALIZED (
                {relevant_sql}
            )
            {eligible_sql}
        """
        filtered = f"""
            FROM relevant r
            JOIN selected_tags s USING (server, map, tag)
            {eligible_join}
        """
        params = (
            involved_params
            + selected_params
            + condition_params
            + [request.start, request.end]
        )
        if count_only:
            sql += f"""
                SELECT count(*) AS result_rows,
                       count(DISTINCT r.time_stamp) AS matching_timestamps
                {filtered}
            """
        else:
            sql += f"""
                SELECT r.time_stamp, r.tag, r.value, r.units, r.area,
                       r.description, r.server, r.map, r.source_time
                {filtered}
            """
            if ordered:
                sql += (
                    " ORDER BY r.time_stamp, r.tag, r.server, r.map, "
                    "r.source_time NULLS LAST, r.value"
                )
            if limit is not None:
                if limit < 1:
                    raise ValueError("Limit must be positive.")
                sql += f" LIMIT {int(limit)}"
        return sql, params

    def _materialize_unified(
        self,
        request: QueryRequest,
        *,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> duckdb.DuckDBPyConnection:
        self._check_cancelled()
        requested_identities = (
            *request.selected_tags,
            *(item.identity for item in request.conditions),
        )
        requested_keys = frozenset(
            identity.key for identity in requested_identities
        )
        requested_sample_seconds = trend_interval_seconds(
            request.sample_seconds
        )
        if (
            self._unified_connection is not None
            and self._unified_import_version == self._import_version
            and self._unified_start is not None
            and self._unified_end is not None
            and self._unified_start <= request.start
            and self._unified_end >= request.end
            and self._unified_identity_keys.issuperset(requested_keys)
            and self._unified_sample_seconds == requested_sample_seconds
        ):
            return self._unified_connection
        self._clear_unified_cache()
        if self.is_live:
            connection = duckdb.connect(":memory:")
        else:
            if self.source.path is None or not self.source.path.exists():
                raise FileNotFoundError(
                    f"Historian database not found: {self.source.path}"
                )
            connection = duckdb.connect(str(self.source.path), read_only=True)
        connection.execute("SET threads TO 4")
        connection.execute("SET preserve_insertion_order = false")
        with self._bounded_query(connection):
            connection.execute(
                """
                CREATE TEMP TABLE unified_history (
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
        identities: list[TagIdentity] = []
        seen: set[tuple[str, str, str]] = set()
        for identity in (*request.selected_tags, *(item.identity for item in request.conditions)):
            if identity.source_kind == "historian" and identity.key not in seen:
                identities.append(identity)
                seen.add(identity.key)
        if identities:
            if self.is_live:
                from .live_ip21 import iter_history

                batch: list[tuple[object, ...]] = []
                history_options: dict[str, object] = {
                    "sample_seconds": requested_sample_seconds,
                }
                if progress_callback is not None:
                    history_options["progress_callback"] = progress_callback
                for row in iter_history(
                    identities,
                    request.start,
                    request.end,
                    **history_options,
                ):
                    self._check_cancelled()
                    raw_value = row[2]
                    try:
                        numeric_value = float(
                            str(raw_value).replace(",", "").strip()
                        )
                        if not math.isfinite(numeric_value):
                            numeric_value = None
                    except (TypeError, ValueError):
                        numeric_value = None
                    value_text = (
                        f"{numeric_value:.15g}"
                        if numeric_value is not None
                        else str(raw_value)
                    )
                    batch.append(
                        (
                            row[0],
                            row[1],
                            value_text,
                            numeric_value,
                            row[3],
                            row[4],
                            row[5],
                            row[6],
                            row[7],
                            row[8] if len(row) > 8 else row[0],
                        )
                    )
                    if len(batch) >= _UNIFIED_BATCH_SIZE:
                        with self._bounded_query(connection):
                            _insert_unified_rows(connection, batch)
                        batch.clear()
                if batch:
                    with self._bounded_query(connection):
                        _insert_unified_rows(connection, batch)
            else:
                table = _safe_identifier(self.source.table)
                timestamp = _safe_identifier(self.source.timestamp_column)
                value = _safe_identifier(self.source.value_column)
                identity_values = ", ".join("(?, ?, ?)" for _ in identities)
                identity_params: list[object] = []
                for identity in identities:
                    identity_params.extend(_identity_params(identity))
                if self.source.has_row_metadata:
                    metadata_sql = (
                        "coalesce(cast(h.units AS VARCHAR), ''), "
                        "coalesce(cast(h.area AS VARCHAR), ''), "
                        "coalesce(cast(h.description AS VARCHAR), '')"
                    )
                else:
                    metadata_sql = "''::VARCHAR, ''::VARCHAR, ''::VARCHAR"
                with self._bounded_query(connection):
                    connection.execute(
                        f"""
                        INSERT INTO unified_history
                        WITH requested(server, map, tag) AS (
                            VALUES {identity_values}
                        )
                        SELECT
                            h.{timestamp},
                            h.tag,
                            cast(h.{value} AS VARCHAR),
                            try_cast(h.{value} AS DOUBLE),
                            {metadata_sql},
                            h.server,
                            h.map,
                            h.{timestamp}
                        FROM {table} h
                        JOIN requested r USING (server, map, tag)
                        WHERE h.{timestamp} >= ? AND h.{timestamp} <= ?
                        """,
                        identity_params + [request.start, request.end],
                    )
        involved_keys = {
            identity.key
            for identity in (*request.selected_tags, *(item.identity for item in request.conditions))
            if identity.source_kind != "historian"
        }
        imported_batch: list[tuple[object, ...]] = []
        for item in self._imports:
            for row in item.rows:
                if row.identity.key not in involved_keys:
                    continue
                if row.time_stamp < request.start or row.time_stamp > request.end:
                    continue
                imported_batch.append(
                    (
                        row.time_stamp,
                        row.identity.tag,
                        row.value_text,
                        row.value_num,
                        row.identity.units,
                        row.identity.area,
                        row.identity.description,
                        row.identity.server,
                        row.identity.map_name,
                        row.source_time,
                    )
                )
        if imported_batch:
            with self._bounded_query(connection):
                _insert_unified_rows(connection, imported_batch)
        self._unified_connection = connection
        self._unified_signature = (request, self._import_version)
        self._unified_identity_keys = requested_keys
        self._unified_start = request.start
        self._unified_end = request.end
        self._unified_import_version = self._import_version
        self._unified_sample_seconds = requested_sample_seconds
        return connection

    def preload(
        self,
        request: QueryRequest,
        *,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> None:
        """Materialize one reusable superset read for related live queries."""
        self._validate(request)
        if self._uses_unified_history(request):
            self._materialize_unified(
                request,
                progress_callback=progress_callback,
            )

    def summarize(self, request: QueryRequest) -> QuerySummary:
        sql, params = self.build_query(request, count_only=True)
        if self._uses_unified_history(request):
            row = self._fetchone(self._materialize_unified(request), sql, params)
        else:
            with self.connect() as connection:
                row = self._fetchone(connection, sql, params)
        return QuerySummary(result_rows=int(row[0]), matching_timestamps=int(row[1]))

    def preview(self, request: QueryRequest, limit: int) -> list[tuple[object, ...]]:
        sql, params = self.build_query(request, limit=limit)
        if self._uses_unified_history(request):
            rows = self._fetchall(self._materialize_unified(request), sql, params)
            numeric_keys = {identity.key for identity in request.selected_tags if identity.numeric}
            converted: list[tuple[object, ...]] = []
            for row in rows:
                values = list(row)
                key = (str(values[6]), str(values[7]), str(values[1]))
                if key in numeric_keys:
                    try:
                        values[2] = float(str(values[2]).replace(",", ""))
                    except ValueError:
                        pass
                converted.append(tuple(values))
            return converted
        with self.connect() as connection:
            return self._fetchall(connection, sql, params)

    def chart_rows(self, request: QueryRequest) -> list[tuple[object, ...]]:
        """Return bounded chart data, preserving numeric extrema and text events."""
        selected_tags = tuple(request.selected_tags)
        if not selected_tags:
            return []
        points_per_series = max(
            MIN_CHART_POINTS_PER_SERIES,
            min(
                MAX_CHART_POINTS_PER_SERIES,
                MAX_CHART_PREVIEW_POINTS // len(selected_tags),
            ),
        )
        # This query applies its own window ordering below. Avoid sorting the
        # complete source once before those window operations.
        base_sql, params = self.build_query(request, ordered=False)
        bucket_count = max(1, points_per_series // 2)
        params.append(bucket_count)
        sql = f"""
            WITH chart_source AS (
                {base_sql}
            ),
            ranked AS (
                SELECT chart_source.*,
                       row_number() OVER (
                           PARTITION BY server, map, tag
                           ORDER BY time_stamp, source_time NULLS LAST, value
                       ) AS series_row,
                       count(*) OVER (
                           PARTITION BY server, map, tag
                       ) AS series_count
                FROM chart_source
            ),
            bucketed AS (
                SELECT ranked.*,
                       floor(
                           (series_row - 1)
                           * least(series_count, CAST(? AS BIGINT))
                           / series_count
                       ) AS sample_bucket,
                       try_cast(
                           replace(CAST(value AS VARCHAR), ',', '')
                           AS DOUBLE
                       ) AS chart_value
                FROM ranked
            ),
            extrema AS (
                SELECT bucketed.*,
                       row_number() OVER (
                           PARTITION BY server, map, tag, sample_bucket
                           ORDER BY chart_value NULLS LAST, series_row
                       ) AS bucket_low_row,
                       row_number() OVER (
                           PARTITION BY server, map, tag, sample_bucket
                           ORDER BY chart_value DESC NULLS LAST, series_row
                       ) AS bucket_high_row
                FROM bucketed
            )
            SELECT time_stamp, tag, value, units, area, description,
                   server, map, source_time
            FROM extrema
            WHERE series_row = 1
               OR series_row = series_count
               OR bucket_low_row = 1
               OR bucket_high_row = 1
            ORDER BY time_stamp, tag, server, map,
                     source_time NULLS LAST, value
        """
        if self._uses_unified_history(request):
            rows = self._fetchall(self._materialize_unified(request), sql, params)
        else:
            with self.connect() as connection:
                rows = self._fetchall(connection, sql, params)
        numeric_keys = {
            identity.key for identity in selected_tags if identity.numeric
        }
        converted: list[tuple[object, ...]] = []
        for row in rows:
            values = list(row)
            key = (str(values[6]), str(values[7]), str(values[1]))
            if key in numeric_keys:
                try:
                    values[2] = float(str(values[2]).replace(",", ""))
                except (TypeError, ValueError):
                    pass
            converted.append(tuple(values))
        return converted

    def condition_matching_ranges(
        self,
        request: QueryRequest,
    ) -> tuple[tuple[datetime, datetime], ...]:
        """Return contiguous runs where the requested condition logic matched.

        Chart rows are downsampled after condition matching, so their timestamp
        spacing cannot reliably identify excluded periods. This query uses the
        undownsampled matching timestamps instead.
        """
        if not request.conditions:
            return ()

        condition_tags: list[TagIdentity] = []
        seen: set[tuple[str, str, str]] = set()
        for condition in request.conditions:
            if condition.identity.key in seen:
                continue
            condition_tags.append(condition.identity)
            seen.add(condition.identity.key)
        probe_request = QueryRequest(
            selected_tags=tuple(condition_tags),
            conditions=request.conditions,
            start=request.start,
            end=request.end,
            sample_seconds=request.sample_seconds,
            condition_match_mode=request.condition_match_mode,
        )

        uses_unified_history = self._uses_unified_history(request)
        if uses_unified_history:
            self._validate(probe_request)
            base_sql, params = self._build_unified_query(
                probe_request,
                count_only=False,
                limit=None,
                ordered=False,
            )
        else:
            base_sql, params = self.build_query(probe_request, ordered=False)
        sql = f"""
            WITH matching_rows AS (
                {base_sql}
            )
            SELECT DISTINCT time_stamp
            FROM matching_rows
            ORDER BY time_stamp
        """
        if uses_unified_history:
            # The original materialization already includes every condition
            # identity. Reusing it avoids a second live Aspen history read.
            rows = self._fetchall(
                self._materialize_unified(request),
                sql,
                params,
            )
        else:
            with self.connect() as connection:
                rows = self._fetchall(connection, sql, params)

        timestamps = tuple(
            row[0]
            for row in rows
            if row and isinstance(row[0], datetime)
        )
        if not timestamps:
            return ()

        maximum_contiguous_gap = timedelta(
            seconds=trend_interval_seconds(request.sample_seconds) * 1.5
        )
        ranges: list[tuple[datetime, datetime]] = []
        run_start = timestamps[0]
        previous = timestamps[0]
        for timestamp in timestamps[1:]:
            if timestamp - previous > maximum_contiguous_gap:
                ranges.append((run_start, previous))
                run_start = timestamp
            previous = timestamp
        ranges.append((run_start, previous))
        return tuple(ranges)

    @contextmanager
    def stream(self, request: QueryRequest):
        sql, params = self.build_query(request)
        if self._uses_unified_history(request):
            connection = self._materialize_unified(request)
            with self._bounded_query(connection):
                yield connection.execute(sql, params)
            return
        with self.connect() as connection:
            with self._bounded_query(connection):
                cursor = connection.execute(sql, params)
                yield cursor
