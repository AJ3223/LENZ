from __future__ import annotations

import csv
import json
import math
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb

from lenz.config import SourceSpec
from lenz.database import ALLOWED_OPERATORS
from lenz.models import TagIdentity

from .models import AnalysisRequest
from .report import write_html_report, write_results_readme
from .workbook import write_event_study_workbook


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _identifier(value: str) -> str:
    if not value.replace("_", "").isalnum() or value[0].isdigit():
        raise ValueError(f"Unsafe database identifier: {value!r}")
    return f'"{value}"'


def _json_default(value: Any) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _write_query_csv(
    connection: duckdb.DuckDBPyConnection,
    path: Path,
    sql: str,
    parameters: list[Any] | None = None,
) -> int:
    cursor = connection.execute(sql, parameters or [])
    columns = [item[0] for item in cursor.description]
    count = 0
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        while True:
            rows = cursor.fetchmany(25_000)
            if not rows:
                break
            writer.writerows(rows)
            count += len(rows)
    return count


def _fetch_dicts(
    connection: duckdb.DuckDBPyConnection,
    sql: str,
    parameters: list[Any] | None = None,
) -> list[dict[str, Any]]:
    cursor = connection.execute(sql, parameters or [])
    columns = [item[0] for item in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _candidate_values(start: float, end: float, step: float) -> list[float]:
    values = []
    value = start
    while value <= end + step / 1000:
        values.append(round(value, 8))
        value += step
    return values


def _descriptive_statistics(values: list[float]) -> dict[str, float | int | None]:
    cleaned = sorted(value for value in values if math.isfinite(value))
    if not cleaned:
        return {
            "count": 0,
            "average": None,
            "median": None,
            "minimum": None,
            "maximum": None,
        }
    return {
        "count": len(cleaned),
        "average": sum(cleaned) / len(cleaned),
        "median": _median(cleaned),
        "minimum": cleaned[0],
        "maximum": cleaned[-1],
    }


def _temperature_band_rows(
    recovery_events: list[dict[str, Any]], step: float
) -> list[dict[str, Any]]:
    bands: dict[float, list[float]] = {}
    for event in recovery_events:
        before = event.get("performance_before")
        recovery = event.get("performance_recovery")
        if not isinstance(before, (int, float)) or not isinstance(
            recovery, (int, float)
        ):
            continue
        lower = math.floor(float(before) / step) * step
        bands.setdefault(round(lower, 8), []).append(float(recovery))
    rows = []
    for lower, recoveries in sorted(bands.items()):
        stats = _descriptive_statistics(recoveries)
        rows.append(
            {
                "band_start": lower,
                "band_end": lower + step,
                "wash_count": stats["count"],
                "average_recovery": stats["average"],
                "median_recovery": stats["median"],
                "minimum_recovery": stats["minimum"],
                "maximum_recovery": stats["maximum"],
            }
        )
    return rows


def _role_rows(request: AnalysisRequest) -> list[tuple[str, TagIdentity]]:
    rows = [
        ("inlet_temperature", request.inlet_temperature),
        ("outlet_temperature", request.outlet_temperature),
        ("process_flow", request.process_flow),
        ("wash_signal", request.wash_signal),
    ]
    optional = (
        ("demand_signal", request.demand_signal),
        ("production_signal", request.production_signal),
        ("run_signal", request.run_signal),
        ("utility_pressure", request.utility_pressure),
        ("controller_output", request.controller_output),
        ("utility_path_signal", request.utility_path_signal),
    )
    rows.extend((role, identity) for role, identity in optional if identity)
    return rows


@contextmanager
def _analysis_connection(
    source: SourceSpec,
    request: AnalysisRequest,
    roles: list[tuple[str, TagIdentity]],
):
    if source.kind != "live-ip21":
        if source.path is None or not source.path.exists():
            raise FileNotFoundError(f"Historian database not found: {source.path}")
        connection = duckdb.connect(str(source.path), read_only=True)
        try:
            yield connection
        finally:
            connection.close()
        return

    from lenz.live_ip21 import iter_history

    connection = duckdb.connect(":memory:")
    try:
        connection.execute(
            """
            CREATE TABLE live_history (
                time_stamp TIMESTAMP,
                tag VARCHAR,
                value DOUBLE,
                units VARCHAR,
                area VARCHAR,
                description VARCHAR,
                server VARCHAR,
                map VARCHAR
            )
            """
        )
        unique: list[TagIdentity] = []
        seen: set[tuple[str, str, str]] = set()
        for _role, identity in roles:
            if identity.key not in seen:
                unique.append(identity)
                seen.add(identity.key)
        batch: list[tuple[object, ...]] = []
        for row in iter_history(unique, request.start, request.end):
            batch.append(row)
            if len(batch) >= 25_000:
                connection.executemany(
                    "INSERT INTO live_history VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    batch,
                )
                batch.clear()
        if batch:
            connection.executemany(
                "INSERT INTO live_history VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                batch,
            )
        yield connection
    finally:
        connection.close()


def _demand_predicate(request: AnalysisRequest, alias: str = "") -> str:
    if request.demand_signal is None or request.settings.demand_value is None:
        return "true"
    operator = request.settings.demand_operator
    if operator not in ALLOWED_OPERATORS:
        raise ValueError(f"Unsupported demand operator: {operator}")
    prefix = f"{alias}." if alias else ""
    return f"{prefix}demand_signal {operator} ?"


def _production_predicate(request: AnalysisRequest, alias: str = "") -> str:
    if request.production_signal is None or request.settings.production_value is None:
        return "true"
    operator = request.settings.production_operator
    if operator not in ALLOWED_OPERATORS:
        raise ValueError(f"Unsupported production operator: {operator}")
    prefix = f"{alias}." if alias else ""
    return f"{prefix}production_signal {operator} ?"


def _state_predicate(column: str, active_when: str) -> str:
    if active_when == "high":
        return f"{column} > 0.5"
    if active_when == "low":
        return f"{column} <= 0.5"
    raise ValueError("Discrete active state must be 'high' or 'low'.")


def run_analysis(
    source: SourceSpec,
    request: AnalysisRequest,
) -> dict[str, Any]:
    """Run a timestamp-aligned, auditable wash-event study."""
    if request.start >= request.end:
        raise ValueError("The analysis start must be before the end.")
    settings = request.settings
    if settings.service not in {"heating", "cooling"}:
        raise ValueError("Service must be heating or cooling.")
    if settings.candidate_step <= 0:
        raise ValueError("Candidate step must be positive.")
    if settings.candidate_minimum >= settings.candidate_maximum:
        raise ValueError("Candidate minimum must be below candidate maximum.")
    if settings.full_wash_minutes <= 0:
        raise ValueError("Full-wash duration must be positive.")
    if settings.minimum_process_flow < 0:
        raise ValueError("Minimum Flow 1 cannot be negative.")
    if settings.minimum_candidate_washes < 1:
        raise ValueError("Minimum washes on each side must be at least one.")
    wash_on = _state_predicate("wash_signal", settings.wash_active_when)
    run_on = _state_predicate("run_signal", settings.run_active_when)
    utility_path_on = _state_predicate(
        "utility_path_signal", settings.utility_path_active_when
    )
    output = request.output_directory
    output.mkdir(parents=True, exist_ok=True)
    role_rows = _role_rows(request)
    requested_values = ",\n".join(
        "("
        + ", ".join(
            (
                _quote(role),
                _quote(identity.server),
                _quote(identity.map_name),
                _quote(identity.tag),
            )
        )
        + ")"
        for role, identity in role_rows
    )
    pivots = ",\n".join(
        f"max(h.{_identifier(source.value_column)}) "
        f"FILTER (WHERE r.role={_quote(role)}) AS {_identifier(role)}"
        for role, _identity in role_rows
    )
    present_roles = {role for role, _identity in role_rows}
    optional_columns = {
        "demand_signal": "0.0",
        "production_signal": "NULL::DOUBLE",
        "run_signal": (
            "1.0" if settings.run_active_when == "high" else "0.0"
        ),
        "utility_pressure": "NULL::DOUBLE",
        "controller_output": "NULL::DOUBLE",
        "utility_path_signal": (
            "1.0"
            if settings.utility_path_active_when == "high"
            else "0.0"
        ),
    }
    defaults = ",\n".join(
        f"{expression} AS {_identifier(role)}"
        for role, expression in optional_columns.items()
        if role not in present_roles
    )
    if defaults:
        defaults = ",\n" + defaults

    table = _identifier(source.table)
    timestamp = _identifier(source.timestamp_column)
    aligned_sql = f"""
        WITH requested(role, server, map, tag) AS (
            VALUES {requested_values}
        )
        SELECT
            h.{timestamp} AS timestamp,
            {pivots}
            {defaults}
        FROM {table} h
        JOIN requested r USING (server, map, tag)
        WHERE h.{timestamp} >= ? AND h.{timestamp} <= ?
        GROUP BY h.{timestamp}
        ORDER BY h.{timestamp}
    """
    performance_expression = (
        "outlet_temperature-inlet_temperature"
        if settings.service == "heating"
        else "inlet_temperature-outlet_temperature"
    )

    with _analysis_connection(source, request, role_rows) as connection:
        connection.execute("SET threads TO 4")
        connection.execute("SET preserve_insertion_order = false")
        connection.execute(
            "CREATE TEMP TABLE aligned AS " + aligned_sql,
            [request.start, request.end],
        )
        sample_seconds = connection.execute(
            """
            WITH gaps AS (
                SELECT date_diff(
                    'second',
                    timestamp,
                    lead(timestamp) OVER (ORDER BY timestamp)
                ) AS seconds
                FROM aligned
            )
            SELECT median(seconds) FROM gaps WHERE seconds > 0
            """
        ).fetchone()[0]
        if sample_seconds is None:
            raise ValueError("The selected tags have insufficient shared history.")
        sample_minutes = float(sample_seconds) / 60.0
        if sample_minutes <= 0:
            raise ValueError("Historian sampling interval could not be determined.")

        connection.execute(
            f"""
            CREATE TEMP TABLE wash_events AS
            WITH changes AS (
                SELECT
                    timestamp,
                    {wash_on} AS wash_open,
                    CASE
                        WHEN {wash_on}
                         AND NOT coalesce(
                            lag({wash_on})
                                OVER (ORDER BY timestamp),
                            false
                         )
                        THEN 1 ELSE 0
                    END AS event_start
                FROM aligned
            ),
            islands AS (
                SELECT *,
                    sum(event_start) OVER (ORDER BY timestamp) AS event_id
                FROM changes
            )
            SELECT
                event_id,
                min(timestamp) AS wash_start,
                max(timestamp) AS wash_end,
                date_diff('second', min(timestamp), max(timestamp)) / 60.0
                    + {sample_minutes} AS wash_duration_minutes,
                CASE
                    WHEN date_diff(
                        'second', min(timestamp), max(timestamp)
                    ) / 60.0 + {sample_minutes} >= ?
                        THEN 'full_wash'
                    ELSE 'partial_or_test_activation'
                END AS wash_event_type
            FROM islands
            WHERE wash_open
            GROUP BY event_id
            """,
            [settings.full_wash_minutes],
        )
        connection.execute(
            f"""
            CREATE TEMP TABLE row_data AS
            WITH marked AS (
                SELECT
                    a.*,
                    e.event_id AS wash_event_id,
                    e.wash_event_type,
                    e.event_id IS NOT NULL AS wash_in_progress
                FROM aligned a
                LEFT JOIN wash_events e
                  ON a.timestamp BETWEEN e.wash_start AND e.wash_end
            ),
            calculated AS (
                SELECT *,
                    {performance_expression} AS performance_value
                FROM marked
            )
            SELECT *,
                process_flow >= ? AS flow_valid,
                performance_value > 0 AS performance_valid,
                inlet_temperature IS NOT NULL
                  AND outlet_temperature IS NOT NULL
                  AND process_flow IS NOT NULL
                  AND wash_signal IS NOT NULL
                  AND process_flow >= ?
                  AND performance_value > 0
                  AND {run_on}
                  AND {utility_path_on}
                  AND NOT wash_in_progress AS data_valid,
                concat_ws(
                    ';',
                    CASE WHEN inlet_temperature IS NULL
                        THEN 'missing_inlet_temperature' END,
                    CASE WHEN outlet_temperature IS NULL
                        THEN 'missing_outlet_temperature' END,
                    CASE WHEN process_flow IS NULL
                        THEN 'missing_process_flow' END,
                    CASE WHEN wash_signal IS NULL
                        THEN 'missing_wash_signal' END,
                    CASE WHEN process_flow < ?
                        THEN 'flow_below_minimum' END,
                    CASE WHEN performance_value <= 0
                        THEN 'nonpositive_temperature_change' END,
                    CASE WHEN NOT ({run_on})
                        THEN 'equipment_not_running' END,
                    CASE WHEN NOT ({utility_path_on})
                        THEN 'utility_path_not_open' END,
                    CASE WHEN wash_in_progress
                        THEN 'wash_in_progress' END
                ) AS invalid_reason
            FROM calculated
            """,
            [
                settings.minimum_process_flow,
                settings.minimum_process_flow,
                settings.minimum_process_flow,
            ],
        )
        connection.execute(
            f"""
            CREATE TEMP TABLE cycles AS
            WITH state AS (
                SELECT *,
                    process_flow >= ?
                      AND {run_on}
                      AND NOT wash_in_progress AS cycle_on
                FROM row_data
            ),
            transitions AS (
                SELECT *,
                    CASE
                        WHEN cycle_on
                         AND NOT coalesce(
                            lag(cycle_on) OVER (ORDER BY timestamp),
                            false
                         )
                        THEN 1 ELSE 0
                    END AS cycle_start_flag
                FROM state
            ),
            islands AS (
                SELECT *,
                    sum(cycle_start_flag) OVER (ORDER BY timestamp)
                        AS cycle_group
                FROM transitions
            ),
            summary AS (
                SELECT
                    cycle_group,
                    min(timestamp) AS cycle_start,
                    max(timestamp) AS cycle_end,
                    date_diff(
                        'second', min(timestamp), max(timestamp)
                    ) / 60.0 + {sample_minutes} AS cycle_minutes,
                    count(*) FILTER (WHERE data_valid) AS valid_samples
                FROM islands
                WHERE cycle_on
                GROUP BY cycle_group
                HAVING date_diff(
                    'second', min(timestamp), max(timestamp)
                ) / 60.0 + {sample_minutes} >= ?
            ),
            ordered AS (
                SELECT *,
                    row_number() OVER (ORDER BY cycle_start) AS cycle_id,
                    lead(cycle_start) OVER (ORDER BY cycle_start)
                        AS next_cycle_start
                FROM summary
            ),
            labeled AS (
                SELECT
                    c.*,
                    count(DISTINCT e.event_id) AS wash_activations_after,
                    count(DISTINCT e.event_id) FILTER (
                        WHERE e.wash_event_type='full_wash'
                    ) AS full_washes_after,
                    max(e.wash_duration_minutes)
                        AS longest_wash_minutes_after
                FROM ordered c
                LEFT JOIN wash_events e
                  ON e.wash_start > c.cycle_end
                 AND e.wash_end < c.next_cycle_start
                GROUP BY ALL
            )
            SELECT *,
                CASE
                    WHEN full_washes_after > 0 THEN 'full_wash'
                    WHEN wash_activations_after > 0
                        THEN 'partial_or_test_activation'
                    ELSE 'no_wash'
                END AS wash_after_cycle
            FROM labeled
            ORDER BY cycle_start
            """,
            [settings.minimum_process_flow, settings.minimum_cycle_minutes],
        )

        demand_predicate = _demand_predicate(request, "r")
        production_predicate = _production_predicate(request, "r")
        demand_parameters = (
            [settings.demand_value]
            if request.demand_signal is not None
            and settings.demand_value is not None
            else []
        )
        production_parameters = (
            [settings.production_value]
            if request.production_signal is not None
            and settings.production_value is not None
            else []
        )
        connection.execute(
            f"""
            CREATE TEMP TABLE cycle_performance AS
            SELECT
                c.cycle_id,
                c.cycle_start,
                c.cycle_end,
                c.wash_after_cycle,
                count(*) AS comparable_samples,
                median(r.performance_value) AS performance,
                median(r.inlet_temperature) AS inlet_temperature,
                median(r.outlet_temperature) AS outlet_temperature,
                median(r.process_flow) AS process_flow,
                median(r.demand_signal) AS demand_signal,
                median(r.production_signal) AS production_signal,
                median(r.utility_pressure) AS utility_pressure,
                median(r.controller_output) AS controller_output
            FROM cycles c
            JOIN row_data r
              ON r.timestamp BETWEEN c.cycle_start AND c.cycle_end
            WHERE r.data_valid
              AND {demand_predicate}
              AND {production_predicate}
            GROUP BY
                c.cycle_id, c.cycle_start, c.cycle_end, c.wash_after_cycle
            HAVING count(*) * {sample_minutes} >= ?
            """,
            demand_parameters
            + production_parameters
            + [settings.minimum_comparable_minutes],
        )
        connection.execute(
            """
            CREATE TEMP TABLE performance_pairs AS
            SELECT
                p.cycle_id,
                p.cycle_start,
                p.cycle_end,
                p.wash_after_cycle,
                p.performance AS performance_before,
                n.performance AS performance_after,
                n.performance-p.performance AS performance_recovery,
                p.inlet_temperature AS inlet_before,
                n.inlet_temperature AS inlet_after,
                p.outlet_temperature AS outlet_before,
                n.outlet_temperature AS outlet_after,
                n.outlet_temperature-p.outlet_temperature AS outlet_change,
                p.process_flow AS flow_before,
                n.process_flow AS flow_after,
                p.demand_signal AS demand_before,
                n.demand_signal AS demand_after,
                p.production_signal AS production_before,
                n.production_signal AS production_after,
                n.production_signal-p.production_signal AS production_change,
                p.utility_pressure AS pressure_before,
                n.utility_pressure AS pressure_after,
                n.utility_pressure-p.utility_pressure AS pressure_change,
                p.controller_output AS output_before,
                n.controller_output AS output_after
            FROM cycle_performance p
            JOIN cycle_performance n
              ON n.cycle_id=p.cycle_id+1
            """
        )

        clean_candidates = []
        for threshold in _candidate_values(
            settings.candidate_minimum,
            settings.candidate_maximum,
            settings.candidate_step,
        ):
            row = connection.execute(
                """
                SELECT
                    count(*) FILTER (WHERE performance_before < ?),
                    median(performance_recovery)
                        FILTER (WHERE performance_before < ?),
                    100.0 * avg(
                        (performance_recovery > ?)::INTEGER
                    ) FILTER (WHERE performance_before < ?),
                    count(*) FILTER (WHERE performance_before >= ?),
                    median(performance_recovery)
                        FILTER (WHERE performance_before >= ?)
                FROM performance_pairs
                WHERE wash_after_cycle='full_wash'
                """,
                [
                    threshold,
                    threshold,
                    settings.meaningful_recovery,
                    threshold,
                    threshold,
                    threshold,
                ],
            ).fetchone()
            clean_candidates.append(
                {
                    "threshold": threshold,
                    "washes_below": row[0],
                    "median_recovery_below": row[1],
                    "pct_useful_recovery_below": row[2],
                    "washes_at_or_above": row[3],
                    "median_recovery_at_or_above": row[4],
                }
            )
        eligible_clean = [
            row
            for row in clean_candidates
            if row["washes_below"] >= settings.minimum_candidate_washes
            and row["washes_at_or_above"] >= settings.minimum_candidate_washes
            and row["median_recovery_below"] is not None
            and row["median_recovery_at_or_above"] is not None
        ]
        selected_clean = (
            max(
                eligible_clean,
                key=lambda row: (
                    row["pct_useful_recovery_below"] or 0,
                    (row["median_recovery_below"] or 0)
                    - (row["median_recovery_at_or_above"] or 0),
                    row["washes_below"],
                ),
            )
            if eligible_clean
            else None
        )

        warning_candidates: list[dict[str, Any]] = []
        timing_events: list[dict[str, Any]] = []
        all_timing_events: list[dict[str, Any]] = []
        selected_warning = None
        if selected_clean:
            clean_threshold = float(selected_clean["threshold"])
            warning_values = _candidate_values(
                clean_threshold + settings.candidate_step,
                settings.candidate_maximum + 5 * settings.candidate_step,
                settings.candidate_step,
            )
            for warning_threshold in warning_values:
                timing_rows = _timing_rows(
                    connection,
                    request,
                    sample_minutes,
                    clean_threshold,
                    warning_threshold,
                )
                all_timing_events.extend(
                    {
                        **row,
                        "warning_threshold": warning_threshold,
                        "clean_threshold": clean_threshold,
                    }
                    for row in timing_rows
                )
                paired = [
                    row
                    for row in timing_rows
                    if row["warning_alarm"] is not None
                    and row["clean_alarm"] is not None
                ]
                leads = sorted(row["warning_lead_hours"] for row in paired)
                median_lead = _median(leads)
                warning_candidates.append(
                    {
                        "warning_threshold": warning_threshold,
                        "clean_threshold": clean_threshold,
                        "qualifying_cycles": len(paired),
                        "median_warning_lead_hours": median_lead,
                        "cycles_with_at_least_one_hour": sum(
                            value >= 1 for value in leads
                        ),
                        "cycles_with_at_least_two_hours": sum(
                            value >= 2 for value in leads
                        ),
                        "cycles_with_no_advance_warning": sum(
                            value == 0 for value in leads
                        ),
                    }
                )
            meeting_target = [
                row
                for row in warning_candidates
                if row["median_warning_lead_hours"] is not None
                and row["median_warning_lead_hours"]
                >= settings.warning_target_hours
            ]
            available_warning = [
                row
                for row in warning_candidates
                if row["median_warning_lead_hours"] is not None
            ]
            selected_warning = (
                min(meeting_target, key=lambda row: row["warning_threshold"])
                if meeting_target
                else (
                    max(
                        available_warning,
                        key=lambda row: row["median_warning_lead_hours"],
                    )
                    if available_warning
                    else None
                )
            )
            if selected_warning:
                timing_events = _timing_rows(
                    connection,
                    request,
                    sample_minutes,
                    clean_threshold,
                    float(selected_warning["warning_threshold"]),
                )

        wash_events = _fetch_dicts(
            connection, "SELECT * FROM wash_events ORDER BY wash_start"
        )
        cycles = _fetch_dicts(
            connection, "SELECT * FROM cycles ORDER BY cycle_start"
        )
        recovery_events = _fetch_dicts(
            connection,
            """
            SELECT * FROM performance_pairs
            WHERE wash_after_cycle='full_wash'
            ORDER BY cycle_start
            """,
        )
        connection.execute(
            f"""
            CREATE TEMP TABLE cycle_degradation AS
            SELECT
                c.cycle_id,
                c.cycle_start,
                c.cycle_end,
                count(*) AS comparable_samples,
                arg_min(r.performance_value, r.timestamp)
                    AS first_temperature_change,
                arg_max(r.performance_value, r.timestamp)
                    AS last_temperature_change,
                regr_slope(
                    r.performance_value,
                    epoch(r.timestamp) / 86400.0
                ) AS temperature_change_slope_per_day,
                -regr_slope(
                    r.performance_value,
                    epoch(r.timestamp) / 86400.0
                ) AS degradation_rate_per_day,
                arg_max(r.performance_value, r.timestamp)
                    - arg_min(r.performance_value, r.timestamp)
                    AS net_temperature_change,
                c.wash_after_cycle
            FROM cycles c
            JOIN row_data r
              ON r.timestamp BETWEEN c.cycle_start AND c.cycle_end
            WHERE r.data_valid
              AND {demand_predicate}
              AND {production_predicate}
            GROUP BY
                c.cycle_id, c.cycle_start, c.cycle_end, c.wash_after_cycle
            HAVING count(*) * {sample_minutes} >= ?
            ORDER BY c.cycle_start
            """,
            demand_parameters
            + production_parameters
            + [settings.minimum_comparable_minutes],
        )
        degradation_rows = _fetch_dicts(
            connection,
            "SELECT * FROM cycle_degradation ORDER BY cycle_start",
        )
        data_summary = connection.execute(
            """
            SELECT
                count(*), min(timestamp), max(timestamp),
                count(*) FILTER (WHERE data_valid)
            FROM row_data
            """
        ).fetchone()
        total_rows = int(data_summary[0])
        quality_checks = [
            (
                "Valid for analysis",
                "count(*) FILTER (WHERE data_valid)",
            ),
            (
                "Missing Side 1 temperature in",
                "count(*) FILTER (WHERE inlet_temperature IS NULL)",
            ),
            (
                "Missing Side 1 temperature out",
                "count(*) FILTER (WHERE outlet_temperature IS NULL)",
            ),
            (
                "Missing Flow 1",
                "count(*) FILTER (WHERE process_flow IS NULL)",
            ),
            (
                "Missing wash signal",
                "count(*) FILTER (WHERE wash_signal IS NULL)",
            ),
            (
                "Flow below minimum",
                "count(*) FILTER (WHERE process_flow < "
                + str(float(settings.minimum_process_flow))
                + ")",
            ),
            (
                "Nonpositive temperature change",
                "count(*) FILTER (WHERE performance_value <= 0)",
            ),
            (
                "Equipment not running",
                f"count(*) FILTER (WHERE NOT ({run_on}))",
            ),
            (
                "Side 2 path not open",
                f"count(*) FILTER (WHERE NOT ({utility_path_on}))",
            ),
            (
                "Wash in progress",
                "count(*) FILTER (WHERE wash_in_progress)",
            ),
        ]
        select_expressions = ", ".join(expression for _label, expression in quality_checks)
        quality_values = connection.execute(
            "SELECT " + select_expressions + " FROM row_data"
        ).fetchone()
        data_quality_rows = [
            {
                "check": label,
                "rows": int(value),
                "percent_of_rows": (100.0 * int(value) / total_rows) if total_rows else 0,
            }
            for (label, _expression), value in zip(quality_checks, quality_values)
        ]
        comparable_parameters = demand_parameters + production_parameters
        comparable_rows = connection.execute(
            f"""
            SELECT count(*)
            FROM row_data r
            WHERE r.data_valid
              AND {demand_predicate}
              AND {production_predicate}
            """,
            comparable_parameters,
        ).fetchone()[0]
        data_quality_rows.insert(
            1,
            {
                "check": "Comparable after Side 2 / Flow 2 conditions",
                "rows": int(comparable_rows),
                "percent_of_rows": (
                    100.0 * int(comparable_rows) / total_rows if total_rows else 0
                ),
            },
        )
        if request.demand_signal is not None and settings.demand_value is not None:
            demand_failures = connection.execute(
                f"""
                SELECT count(*) FROM row_data r
                WHERE r.data_valid AND NOT ({demand_predicate})
                """,
                demand_parameters,
            ).fetchone()[0]
            data_quality_rows.append(
                {
                    "check": "Valid rows failing Side 2 condition",
                    "rows": int(demand_failures),
                    "percent_of_rows": (
                        100.0 * int(demand_failures) / total_rows
                        if total_rows
                        else 0
                    ),
                }
            )
        if (
            request.production_signal is not None
            and settings.production_value is not None
        ):
            production_failures = connection.execute(
                f"""
                SELECT count(*) FROM row_data r
                WHERE r.data_valid AND NOT ({production_predicate})
                """,
                production_parameters,
            ).fetchone()[0]
            data_quality_rows.append(
                {
                    "check": "Valid rows failing Flow 2 condition",
                    "rows": int(production_failures),
                    "percent_of_rows": (
                        100.0 * int(production_failures) / total_rows
                        if total_rows
                        else 0
                    ),
                }
            )
        aligned_export_rows = _write_query_csv(
            connection,
            output / "analysis_data.csv",
            """
            SELECT
                timestamp,
                inlet_temperature,
                outlet_temperature,
                performance_value AS temperature_change,
                process_flow,
                wash_signal,
                demand_signal,
                production_signal,
                run_signal,
                utility_pressure,
                controller_output,
                utility_path_signal,
                wash_event_id,
                wash_event_type,
                data_valid,
                invalid_reason
            FROM row_data
            ORDER BY timestamp
            """,
        )

    status = (
        "threshold_found"
        if selected_clean and selected_warning
        else "insufficient_contrasting_washes"
    )
    temperature_band_rows = _temperature_band_rows(
        recovery_events, settings.candidate_step
    )
    recovery_statistics = _descriptive_statistics(
        [
            float(row["performance_recovery"])
            for row in recovery_events
            if isinstance(row.get("performance_recovery"), (int, float))
        ]
    )
    degradation_statistics = _descriptive_statistics(
        [
            float(row["degradation_rate_per_day"])
            for row in degradation_rows
            if isinstance(row.get("degradation_rate_per_day"), (int, float))
        ]
    )
    warning_statistics = _descriptive_statistics(
        [
            float(row["warning_lead_hours"])
            for row in timing_events
            if isinstance(row.get("warning_lead_hours"), (int, float))
        ]
    )
    summary = {
        "format_version": 1,
        "status": status,
        "source": source.label,
        "start": request.start,
        "end": request.end,
        "sample_minutes": sample_minutes,
        "rows": data_summary[0],
        "analysis_data_rows_exported": aligned_export_rows,
        "valid_rows": data_summary[3],
        "wash_activations": len(wash_events),
        "full_washes": sum(
            row["wash_event_type"] == "full_wash" for row in wash_events
        ),
        "cycles": len(cycles),
        "selected_clean_threshold": (
            selected_clean["threshold"] if selected_clean else None
        ),
        "selected_warning_threshold": (
            selected_warning["warning_threshold"] if selected_warning else None
        ),
        "median_warning_lead_hours": (
            selected_warning["median_warning_lead_hours"]
            if selected_warning
            else None
        ),
        "selected_clean_evidence": selected_clean,
        "selected_warning_evidence": selected_warning,
        "recovery_statistics": recovery_statistics,
        "degradation_statistics": degradation_statistics,
        "warning_time_statistics": warning_statistics,
        "temperature_band_evidence": temperature_band_rows,
        "metadata": asdict(request.metadata),
        "tags": {
            role: {
                "tag": identity.tag,
                "server": identity.server,
                "map": identity.map_name,
                "description": identity.description,
                "units": identity.units,
            }
            for role, identity in role_rows
        },
        "settings": asdict(request.settings),
        "method_notes": [
            "Exact timestamp alignment; no interpolation or fabricated measurements.",
            "A full wash is a continuous wash-signal activation meeting the configured duration.",
            "Side 1 temperature change is temperature out minus temperature in when warming, and temperature in minus temperature out when cooling.",
            (
                "Cleaning candidates require at least "
                f"{settings.minimum_candidate_washes} comparable washes on both "
                "sides of the candidate."
            ),
            "Degradation rate is the negative least-squares slope of temperature change versus elapsed days within each comparable operating cycle; positive means performance declined.",
            "Thresholds are engineering-review candidates, not approved operator limits.",
        ],
    }

    _write_csv(output / "wash_events.csv", wash_events)
    _write_csv(output / "cycles.csv", cycles)
    _write_csv(output / "wash_recovery.csv", recovery_events)
    _write_csv(output / "clean_threshold_candidates.csv", clean_candidates)
    _write_csv(output / "warning_threshold_candidates.csv", warning_candidates)
    _write_csv(output / "threshold_timing.csv", timing_events)
    _write_csv(output / "all_threshold_timing.csv", all_timing_events)
    _write_csv(output / "cycle_degradation.csv", degradation_rows)
    _write_csv(output / "temperature_band_evidence.csv", temperature_band_rows)
    _write_csv(output / "data_quality.csv", data_quality_rows)
    (output / "summary.json").write_text(
        json.dumps(summary, indent=2, default=_json_default) + "\n",
        encoding="utf-8",
    )
    write_html_report(
        output,
        summary,
        recovery_events,
        timing_events,
        data_quality_rows,
        clean_candidates=clean_candidates,
        warning_candidates=warning_candidates,
        wash_events=wash_events,
        degradation_rows=degradation_rows,
        temperature_band_rows=temperature_band_rows,
    )
    write_event_study_workbook(
        output / f"{request.metadata.asset_id}_event_study.xlsx",
        summary=summary,
        roles={role: identity for role, identity in role_rows},
        analysis_data_path=output / "analysis_data.csv",
        wash_events=wash_events,
        recovery_events=recovery_events,
        clean_candidates=clean_candidates,
        warning_candidates=warning_candidates,
        all_timing_events=all_timing_events,
        degradation_rows=degradation_rows,
        data_quality_rows=data_quality_rows,
    )
    write_results_readme(output, request.metadata.asset_id)
    return summary


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    middle = len(values) // 2
    if len(values) % 2:
        return float(values[middle])
    return (float(values[middle - 1]) + float(values[middle])) / 2.0


def _timing_rows(
    connection: duckdb.DuckDBPyConnection,
    request: AnalysisRequest,
    sample_minutes: float,
    clean_threshold: float,
    warning_threshold: float,
) -> list[dict[str, Any]]:
    settings = request.settings
    persistence_rows = max(
        1, int(math.ceil(settings.persistence_minutes / sample_minutes))
    )
    preceding = persistence_rows - 1
    demand_predicate = _demand_predicate(request, "r")
    production_predicate = _production_predicate(request, "r")
    parameters = (
        [settings.demand_value]
        if request.demand_signal is not None
        and settings.demand_value is not None
        else []
    )
    if (
        request.production_signal is not None
        and settings.production_value is not None
    ):
        parameters.append(settings.production_value)
    parameters.extend([warning_threshold, clean_threshold])
    return _fetch_dicts(
        connection,
        f"""
        WITH labeled_cycles AS (
            SELECT *,
                lag(wash_after_cycle) OVER (ORDER BY cycle_start)
                    AS wash_before_cycle
            FROM cycles
        ),
        joined AS (
            SELECT
                c.cycle_id,
                c.cycle_start,
                c.cycle_end,
                c.wash_before_cycle,
                r.timestamp,
                r.performance_value,
                r.data_valid
                  AND {demand_predicate}
                  AND {production_predicate} AS comparable
            FROM labeled_cycles c
            JOIN row_data r
              ON r.timestamp BETWEEN c.cycle_start AND c.cycle_end
        ),
        rolling AS (
            SELECT *,
                count(*) OVER (
                    PARTITION BY cycle_id ORDER BY timestamp
                    ROWS BETWEEN {preceding} PRECEDING AND CURRENT ROW
                ) AS window_rows,
                count(*) FILTER (WHERE comparable) OVER (
                    PARTITION BY cycle_id ORDER BY timestamp
                    ROWS BETWEEN {preceding} PRECEDING AND CURRENT ROW
                ) AS comparable_rows,
                max(performance_value) OVER (
                    PARTITION BY cycle_id ORDER BY timestamp
                    ROWS BETWEEN {preceding} PRECEDING AND CURRENT ROW
                ) AS maximum_performance,
                min(timestamp) OVER (
                    PARTITION BY cycle_id ORDER BY timestamp
                    ROWS BETWEEN {preceding} PRECEDING AND CURRENT ROW
                ) AS window_start
            FROM joined
        ),
        timing AS (
            SELECT
                cycle_id,
                cycle_start,
                cycle_end,
                wash_before_cycle,
                count(*) FILTER (WHERE comparable) AS comparable_samples,
                min(timestamp) FILTER (WHERE comparable) AS comparable_start,
                min(timestamp) FILTER (
                    WHERE window_rows={persistence_rows}
                      AND comparable_rows={persistence_rows}
                      AND date_diff(
                        'second', window_start, timestamp
                      ) / 60.0 <= {settings.persistence_minutes}
                      AND maximum_performance <= ?
                ) AS warning_alarm,
                min(timestamp) FILTER (
                    WHERE window_rows={persistence_rows}
                      AND comparable_rows={persistence_rows}
                      AND date_diff(
                        'second', window_start, timestamp
                      ) / 60.0 <= {settings.persistence_minutes}
                      AND maximum_performance <= ?
                ) AS clean_alarm
            FROM rolling
            GROUP BY
                cycle_id, cycle_start, cycle_end, wash_before_cycle
        )
        SELECT
            cycle_id,
            cycle_start,
            cycle_end,
            comparable_start,
            warning_alarm,
            clean_alarm,
            date_diff(
                'second', comparable_start, warning_alarm
            ) / 3600.0 AS hours_to_warning,
            date_diff(
                'second', warning_alarm, clean_alarm
            ) / 3600.0 AS warning_lead_hours,
            date_diff(
                'second', clean_alarm, cycle_end
            ) / 3600.0 AS hours_from_clean_to_cycle_end,
            comparable_samples
        FROM timing
        WHERE wash_before_cycle='full_wash'
          AND comparable_samples * {sample_minutes}
                >= {settings.minimum_comparable_minutes}
        ORDER BY cycle_start
        """,
        parameters,
    )
