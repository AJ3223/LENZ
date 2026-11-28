from __future__ import annotations

from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any, Iterable


def _fmt(value: Any, digits: int = 2, missing: str = "—") -> str:
    if value is None:
        return missing
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    return escape(str(value))


def _safe_points(
    rows: Iterable[dict[str, Any]], x_key: str, y_key: str
) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []
    for row in rows:
        x = row.get(x_key)
        y = row.get(y_key)
        if isinstance(x, (int, float)) and isinstance(y, (int, float)):
            points.append((float(x), float(y)))
    return points


def _scatter_svg(
    rows: list[dict[str, Any]],
    *,
    x_key: str,
    y_key: str,
    x_label: str,
    y_label: str,
    vertical: float | None = None,
) -> str:
    points = _safe_points(rows, x_key, y_key)
    if not points:
        return '<div class="empty-chart">No comparable points available.</div>'
    width, height = 720, 300
    left, right, top, bottom = 70, 25, 20, 55
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    if vertical is not None:
        xs.append(vertical)
    x_min, x_max = min(xs), max(xs)
    y_min, y_max = min(ys), max(ys)
    x_pad = max((x_max - x_min) * 0.08, 0.5)
    y_pad = max((y_max - y_min) * 0.08, 0.5)
    x_min, x_max = x_min - x_pad, x_max + x_pad
    y_min, y_max = y_min - y_pad, y_max + y_pad

    def sx(value: float) -> float:
        return left + (value - x_min) / (x_max - x_min) * (width - left - right)

    def sy(value: float) -> float:
        return top + (y_max - value) / (y_max - y_min) * (height - top - bottom)

    elements = [
        f'<svg viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="{escape(y_label)} versus {escape(x_label)}">',
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{height-bottom}" class="axis"/>',
        f'<line x1="{left}" y1="{height-bottom}" x2="{width-right}" y2="{height-bottom}" class="axis"/>',
    ]
    for index in range(5):
        x_value = x_min + (x_max - x_min) * index / 4
        x = sx(x_value)
        elements.append(
            f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{height-bottom}" class="grid"/>'
        )
        elements.append(
            f'<text x="{x:.1f}" y="{height-bottom+20}" text-anchor="middle">{x_value:.1f}</text>'
        )
        y_value = y_min + (y_max - y_min) * index / 4
        y = sy(y_value)
        elements.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{width-right}" y2="{y:.1f}" class="grid"/>'
        )
        elements.append(
            f'<text x="{left-10}" y="{y+4:.1f}" text-anchor="end">{y_value:.1f}</text>'
        )
    if vertical is not None:
        x = sx(vertical)
        elements.append(
            f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{height-bottom}" class="threshold"/>'
        )
        elements.append(
            f'<text x="{x+5:.1f}" y="{top+15}" class="threshold-label">{vertical:g}</text>'
        )
    for x_value, y_value in points:
        fill = "#dc2626" if y_value < 0 else "#0f766e"
        elements.append(
            f'<circle cx="{sx(x_value):.1f}" cy="{sy(y_value):.1f}" r="5" fill="{fill}" opacity="0.8"/>'
        )
    elements.extend(
        [
            f'<text x="{(left+width-right)/2:.1f}" y="{height-8}" text-anchor="middle" class="axis-label">{escape(x_label)}</text>',
            f'<text x="16" y="{height/2:.1f}" text-anchor="middle" transform="rotate(-90 16 {height/2:.1f})" class="axis-label">{escape(y_label)}</text>',
            "</svg>",
        ]
    )
    return "".join(elements)


def _bar_svg(
    rows: list[dict[str, Any]],
    *,
    value_key: str,
    label_key: str,
    title: str,
) -> str:
    values = [
        (str(row.get(label_key, "")), float(row[value_key]))
        for row in rows
        if isinstance(row.get(value_key), (int, float))
    ]
    if not values:
        return '<div class="empty-chart">No timing points available.</div>'
    values = values[:30]
    width, height = 720, 300
    left, right, top, bottom = 55, 25, 25, 60
    maximum = max(max(value for _label, value in values), 0.25)
    band = (width - left - right) / len(values)
    elements = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{escape(title)}">',
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{height-bottom}" class="axis"/>',
        f'<line x1="{left}" y1="{height-bottom}" x2="{width-right}" y2="{height-bottom}" class="axis"/>',
    ]
    for index in range(5):
        value = maximum * index / 4
        y = height - bottom - (height - top - bottom) * index / 4
        elements.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{width-right}" y2="{y:.1f}" class="grid"/>'
        )
        elements.append(
            f'<text x="{left-8}" y="{y+4:.1f}" text-anchor="end">{value:.1f}</text>'
        )
    for index, (label, value) in enumerate(values):
        x = left + index * band + band * 0.15
        bar_width = band * 0.7
        bar_height = (height - top - bottom) * value / maximum
        y = height - bottom - bar_height
        fill = "#0f766e" if value >= 2 else "#d97706"
        elements.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_width:.1f}" height="{bar_height:.1f}" fill="{fill}"/>'
        )
        if len(values) <= 18:
            elements.append(
                f'<text x="{x+bar_width/2:.1f}" y="{height-bottom+17}" text-anchor="middle" class="small">{escape(label)}</text>'
            )
    elements.extend(
        [
            f'<text x="{(left+width-right)/2:.1f}" y="{height-10}" text-anchor="middle" class="axis-label">Cycle</text>',
            '<text x="15" y="150" text-anchor="middle" transform="rotate(-90 15 150)" class="axis-label">Warning lead (hours)</text>',
            "</svg>",
        ]
    )
    return "".join(elements)


def _tag_rows(tags: dict[str, dict[str, str]]) -> str:
    labels = {
        "inlet_temperature": "Side 1 temperature in",
        "outlet_temperature": "Side 1 temperature out",
        "process_flow": "Flow 1",
        "wash_signal": "Wash on / off",
        "demand_signal": "Side 2 condition",
        "production_signal": "Flow 2",
        "run_signal": "Running on / off",
        "utility_pressure": "Side 2 pressure",
        "controller_output": "Side 2 control",
        "utility_path_signal": "Side 2 path open",
    }
    rows = []
    for role, tag in tags.items():
        rows.append(
            "<tr>"
            f"<td>{escape(labels.get(role, role))}</td>"
            f"<td><code>{escape(tag.get('tag', ''))}</code></td>"
            f"<td>{escape(tag.get('server', ''))}</td>"
            f"<td>{escape(tag.get('map', ''))}</td>"
            f"<td>{escape(tag.get('units', ''))}</td>"
            "</tr>"
        )
    return "".join(rows)


def _evidence_table(
    rows: list[dict[str, Any]],
    columns: list[tuple[str, str, int | None]],
    *,
    empty: str = "No evidence rows were available.",
) -> str:
    if not rows:
        return f'<p class="note">{escape(empty)}</p>'
    header = "".join(f"<th>{escape(label)}</th>" for _key, label, _digits in columns)
    body = []
    for row in rows:
        cells = []
        for key, _label, digits in columns:
            value = row.get(key)
            if digits is None:
                rendered = escape(str(value)) if value not in (None, "") else "—"
            else:
                rendered = _fmt(value, digits)
            cells.append(f"<td>{rendered}</td>")
        body.append("<tr>" + "".join(cells) + "</tr>")
    return (
        "<div class=\"table-scroll\"><table><thead><tr>"
        + header
        + "</tr></thead><tbody>"
        + "".join(body)
        + "</tbody></table></div>"
    )


def write_html_report(
    output: Path,
    summary: dict[str, Any],
    recovery_rows: list[dict[str, Any]],
    timing_rows: list[dict[str, Any]],
    data_quality_rows: list[dict[str, Any]],
    *,
    clean_candidates: list[dict[str, Any]] | None = None,
    warning_candidates: list[dict[str, Any]] | None = None,
    wash_events: list[dict[str, Any]] | None = None,
    degradation_rows: list[dict[str, Any]] | None = None,
    temperature_band_rows: list[dict[str, Any]] | None = None,
) -> Path:
    metadata = summary["metadata"]
    settings = summary["settings"]
    clean = summary.get("selected_clean_threshold")
    warning = summary.get("selected_warning_threshold")
    lead = summary.get("median_warning_lead_hours")
    evidence = summary.get("selected_clean_evidence") or {}
    clean_candidates = clean_candidates or []
    warning_candidates = warning_candidates or []
    wash_events = wash_events or []
    degradation_rows = degradation_rows or []
    temperature_band_rows = temperature_band_rows or []
    unit = summary["tags"]["outlet_temperature"].get("units") or "temperature units"
    status_found = summary["status"] == "threshold_found"
    if status_found:
        conclusion = (
            f"The data supports an engineering-review candidate of "
            f"<strong>{_fmt(warning, 1)} {escape(unit)} temperature change</strong> "
            f"for planning and <strong>{_fmt(clean, 1)} {escape(unit)}</strong> "
            f"for cleaning, using a {_fmt(settings['persistence_minutes'], 0)}-minute "
            "persistence check under the valid operating conditions below."
        )
        operator_translation = (
            f"Plan a wash when temperature change is at or below "
            f"<strong>{_fmt(warning, 1)} {escape(unit)}</strong> for "
            f"{_fmt(settings['persistence_minutes'], 0)} minutes. Clean when it is "
            f"at or below <strong>{_fmt(clean, 1)} {escape(unit)}</strong> for the "
            "same period. The process engineer must approve this translation before "
            "it becomes an operating instruction."
        )
    else:
        conclusion = (
            "This history does not contain enough contrasting, comparable washes "
            "to issue a threshold candidate. Keep collecting events or revise only "
            "the documented comparability assumptions."
        )
        operator_translation = "No operator setpoint is recommended from this study."

    quality_rows_html = "".join(
        "<tr>"
        f"<td>{escape(str(row['check']))}</td>"
        f"<td>{_fmt(row['rows'])}</td>"
        f"<td>{_fmt(row['percent_of_rows'], 1)}%</td>"
        "</tr>"
        for row in data_quality_rows
    )
    recovery_chart = _scatter_svg(
        recovery_rows,
        x_key="performance_before",
        y_key="performance_recovery",
        x_label=f"Pre-wash temperature change ({unit})",
        y_label=f"Next-cycle recovery ({unit})",
        vertical=float(clean) if clean is not None else None,
    )
    timing_chart = _bar_svg(
        timing_rows,
        value_key="warning_lead_hours",
        label_key="cycle_id",
        title="Warning lead time by post-wash cycle",
    )
    process_purpose = metadata.get("process_purpose") or "Not documented"
    consequence = metadata.get("consequence_of_degradation") or "Not documented"
    operating_note = metadata.get("operating_note") or "None supplied"
    analyst_note = metadata.get("analyst_note") or "None supplied"
    demand_gate = (
        f"{escape(str(settings['demand_operator']))} {_fmt(settings['demand_value'])}"
        if settings.get("demand_value") is not None
        else "Not applied"
    )
    production_gate = (
        f"{escape(str(settings.get('production_operator', '>=')))} "
        f"{_fmt(settings.get('production_value'))}"
        if settings.get("production_value") is not None
        else "Not applied"
    )
    clean_evidence = (
        f"{_fmt(evidence.get('washes_below'))} comparable washes below the candidate "
        f"recovered a median {_fmt(evidence.get('median_recovery_below'))} {escape(unit)}; "
        f"{_fmt(evidence.get('pct_useful_recovery_below'), 1)}% exceeded the defined useful recovery. "
        f"{_fmt(evidence.get('washes_at_or_above'))} washes at or above it recovered a median "
        f"{_fmt(evidence.get('median_recovery_at_or_above'))} {escape(unit)}."
        if status_found
        else "Insufficient contrasting washes."
    )
    recovery_stats = summary.get("recovery_statistics") or {}
    degradation_stats = summary.get("degradation_statistics") or {}
    warning_stats = summary.get("warning_time_statistics") or {}
    full_wash_rows = [
        row for row in wash_events if row.get("wash_event_type") == "full_wash"
    ]
    threshold_table = _evidence_table(
        clean_candidates,
        [
            ("threshold", f"Candidate ({unit})", 1),
            ("washes_below", "Washes below", 0),
            ("pct_useful_recovery_below", "Useful recovery", 1),
            ("median_recovery_below", f"Median recovery below ({unit})", 2),
            ("washes_at_or_above", "Washes at/above", 0),
            ("median_recovery_at_or_above", f"Median recovery at/above ({unit})", 2),
        ],
    )
    warning_table = _evidence_table(
        warning_candidates,
        [
            ("warning_threshold", f"Planning candidate ({unit})", 1),
            ("qualifying_cycles", "Qualifying cycles", 0),
            ("median_warning_lead_hours", "Median warning (h)", 2),
            ("cycles_with_at_least_one_hour", "Cycles ≥1 h", 0),
            ("cycles_with_at_least_two_hours", "Cycles ≥2 h", 0),
            ("cycles_with_no_advance_warning", "No advance warning", 0),
        ],
    )
    band_table = _evidence_table(
        temperature_band_rows,
        [
            ("band_start", f"Band start ({unit})", 1),
            ("band_end", f"Band end ({unit})", 1),
            ("wash_count", "Comparable washes", 0),
            ("average_recovery", "Average recovery", 2),
            ("median_recovery", "Median recovery", 2),
            ("minimum_recovery", "Minimum recovery", 2),
            ("maximum_recovery", "Maximum recovery", 2),
        ],
    )
    wash_table = _evidence_table(
        recovery_rows,
        [
            ("cycle_id", "Cycle", 0),
            ("cycle_start", "Before-cycle start", None),
            ("performance_before", f"Before ({unit})", 2),
            ("performance_after", f"After ({unit})", 2),
            ("performance_recovery", f"Recovery ({unit})", 2),
            ("flow_before", "Flow 1 before", 0),
            ("pressure_before", "Side 2 pressure before", 1),
            ("production_before", "Flow 2 before", 0),
        ],
    )
    degradation_table = _evidence_table(
        degradation_rows,
        [
            ("cycle_id", "Cycle", 0),
            ("cycle_start", "Cycle start", None),
            ("cycle_end", "Cycle end", None),
            ("first_temperature_change", f"First ({unit})", 2),
            ("last_temperature_change", f"Last ({unit})", 2),
            ("degradation_rate_per_day", f"Degradation ({unit}/day)", 2),
            ("wash_after_cycle", "Next event", None),
        ],
    )
    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(metadata['asset_id'])} event study</title>
<style>
:root {{ --navy:#12324a; --teal:#0f766e; --ink:#17212b; --muted:#5b6874; --line:#d7e0e7; --paper:#fff; --wash:#f3f7fa; --amber:#d97706; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; font:15px/1.45 "Segoe UI", Arial, sans-serif; color:var(--ink); background:var(--wash); }}
.page {{ max-width:1180px; margin:0 auto; background:var(--paper); min-height:100vh; box-shadow:0 0 28px rgba(18,50,74,.12); }}
header {{ background:var(--navy); color:white; padding:34px 42px 30px; }}
header h1 {{ margin:0 0 6px; font-size:30px; }}
header p {{ margin:0; color:#dce8f0; }}
main {{ padding:30px 42px 50px; }}
.status {{ border-left:7px solid var(--teal); background:#edf8f6; padding:18px 20px; margin-bottom:24px; font-size:17px; }}
.warning {{ border-left-color:var(--amber); background:#fff7e8; }}
.cards {{ display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:14px; margin:20px 0 26px; }}
.card {{ border:1px solid var(--line); border-radius:8px; padding:15px; }}
.card .label {{ color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.05em; }}
.card .value {{ font-size:25px; color:var(--navy); font-weight:650; margin-top:4px; }}
h2 {{ color:var(--navy); font-size:20px; margin:30px 0 12px; border-bottom:2px solid var(--line); padding-bottom:7px; }}
h3 {{ color:var(--navy); font-size:16px; margin:20px 0 8px; }}
table {{ width:100%; border-collapse:collapse; margin:8px 0 18px; }}
th {{ background:#e8f0f5; color:var(--navy); text-align:left; font-weight:650; }}
th,td {{ padding:9px 10px; border-bottom:1px solid var(--line); vertical-align:top; }}
.table-scroll {{ overflow-x:auto; }}
.stats {{ display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:10px; margin:10px 0 18px; }}
.stat {{ background:#f7fafc; border:1px solid var(--line); border-radius:7px; padding:12px; }}
.stat .label {{ color:var(--muted); font-size:12px; }}
.stat .value {{ color:var(--navy); font-size:20px; font-weight:650; margin-top:3px; }}
.two {{ display:grid; grid-template-columns:1fr 1fr; gap:26px; }}
.chart {{ border:1px solid var(--line); border-radius:8px; padding:10px; overflow:hidden; }}
svg {{ width:100%; height:auto; }}
svg text {{ font:11px "Segoe UI", Arial, sans-serif; fill:#45525e; }}
.axis {{ stroke:#647481; stroke-width:1.3; }}
.grid {{ stroke:#e4eaee; stroke-width:1; }}
.threshold {{ stroke:#dc2626; stroke-width:2; stroke-dasharray:6 4; }}
.threshold-label {{ fill:#dc2626; font-weight:700; }}
.axis-label {{ font-size:12px; font-weight:600; }}
.small {{ font-size:9px; }}
.empty-chart {{ padding:80px 20px; color:var(--muted); text-align:center; }}
.note {{ color:var(--muted); font-size:13px; }}
code {{ font-family:Consolas, monospace; font-size:13px; }}
.files li {{ margin:5px 0; }}
@media (max-width:850px) {{ .cards,.two,.stats {{ grid-template-columns:1fr 1fr; }} main,header {{ padding-left:22px; padding-right:22px; }} }}
@media print {{ body {{ background:white; }} .page {{ box-shadow:none; }} }}
</style>
</head>
<body><div class="page">
<header>
  <h1>{escape(metadata['asset_id'])} — {escape(metadata['study_name'])}</h1>
  <p>LENZ event study • {escape(summary['source'])} • {_fmt(summary['start'])} to {_fmt(summary['end'])}</p>
</header>
<main>
  <div class="status {' ' if status_found else 'warning'}">{conclusion}</div>
  <div class="cards">
    <div class="card"><div class="label">Full washes</div><div class="value">{_fmt(summary['full_washes'])}</div></div>
    <div class="card"><div class="label">Cleaning candidate</div><div class="value">{_fmt(clean,1)} {escape(unit)}</div></div>
    <div class="card"><div class="label">Planning candidate</div><div class="value">{_fmt(warning,1)} {escape(unit)}</div></div>
    <div class="card"><div class="label">Median warning time</div><div class="value">{_fmt(lead)} h</div></div>
  </div>

  <h2>Engineering interpretation</h2>
  <p>{operator_translation}</p>
  <p>{clean_evidence}</p>
  <p class="note">A candidate is not an approved operating limit. Confirm the P&amp;ID scope, instrument health, wash procedure, product/quality context, and maintenance history before issuing an instruction.</p>

  <h2>What the wash history contained</h2>
  <div class="stats">
    <div class="stat"><div class="label">All wash activations</div><div class="value">{_fmt(summary.get('wash_activations'),0)}</div></div>
    <div class="stat"><div class="label">Full washes</div><div class="value">{_fmt(len(full_wash_rows),0)}</div></div>
    <div class="stat"><div class="label">Comparable wash pairs</div><div class="value">{_fmt(recovery_stats.get('count'),0)}</div></div>
    <div class="stat"><div class="label">Average recovery</div><div class="value">{_fmt(recovery_stats.get('average'))} {escape(unit)}</div></div>
    <div class="stat"><div class="label">Median recovery</div><div class="value">{_fmt(recovery_stats.get('median'))} {escape(unit)}</div></div>
  </div>

  <h3>Comparable washes by pre-wash temperature-change band</h3>
  {band_table}
  <p class="note">Bands are half-open: a 10–11 {escape(unit)} band includes values at least 10 and below 11. Continuous measurements rarely occur at one exact value, so bands are more informative than exact-value counts.</p>

  <h2>Why these setpoint candidates were selected</h2>
  <h3>Cleaning-candidate scan</h3>
  {threshold_table}
  <p class="note">“Useful recovery” is the share of washes whose next comparable operating cycle improved by more than {_fmt(settings['meaningful_recovery'])} {escape(unit)}. Candidate selection requires evidence both below and at/above the candidate.</p>
  <h3>Planning-candidate scan</h3>
  {warning_table}
  <p class="note">The planning candidate is the lowest tested value meeting the desired median warning time. If none meets it, the best available lead time is reported.</p>

  <div class="two">
    <section>
      <h2>Process context</h2>
      <table>
        <tr><th>Process purpose</th><td>{escape(process_purpose)}</td></tr>
        <tr><th>Consequence of degradation</th><td>{escape(consequence)}</td></tr>
        <tr><th>Operating note</th><td>{escape(operating_note)}</td></tr>
        <tr><th>Analyst note</th><td>{escape(analyst_note)}</td></tr>
      </table>
    </section>
    <section>
      <h2>Validity window</h2>
      <table>
        <tr><th>Service</th><td>{escape(str(settings['service']).title())}</td></tr>
        <tr><th>Minimum Flow 1</th><td>{_fmt(settings['minimum_process_flow'])}</td></tr>
        <tr><th>Side 2 condition</th><td>{demand_gate}</td></tr>
        <tr><th>Flow 2 condition</th><td>{production_gate}</td></tr>
        <tr><th>Full wash duration</th><td>≥ {_fmt(settings['full_wash_minutes'],0)} min</td></tr>
        <tr><th>Wash signal active</th><td>{escape(str(settings.get('wash_active_when', 'high')).title())}</td></tr>
        <tr><th>Running signal active</th><td>{escape(str(settings.get('run_active_when', 'high')).title())}</td></tr>
        <tr><th>Side 2 path active</th><td>{escape(str(settings.get('utility_path_active_when', 'high')).title())}</td></tr>
        <tr><th>Persistence</th><td>{_fmt(settings['persistence_minutes'],0)} min</td></tr>
        <tr><th>Useful recovery</th><td>&gt; {_fmt(settings['meaningful_recovery'])} {escape(unit)}</td></tr>
      </table>
    </section>
  </div>

  <h2>Wash recovery evidence</h2>
  <div class="chart">{recovery_chart}</div>
  <p class="note">Green points improved after washing; red points did not. Differences in Side 2 pressure, Flow 1, Flow 2, product, and operating mode must still be reviewed.</p>
  <h3>Wash-by-wash raw results</h3>
  {wash_table}

  <h2>How much time is available?</h2>
  <div class="chart">{timing_chart}</div>
  <div class="stats">
    <div class="stat"><div class="label">Qualifying cycles</div><div class="value">{_fmt(warning_stats.get('count'),0)}</div></div>
    <div class="stat"><div class="label">Average warning</div><div class="value">{_fmt(warning_stats.get('average'))} h</div></div>
    <div class="stat"><div class="label">Median warning</div><div class="value">{_fmt(warning_stats.get('median'))} h</div></div>
    <div class="stat"><div class="label">Minimum warning</div><div class="value">{_fmt(warning_stats.get('minimum'))} h</div></div>
    <div class="stat"><div class="label">Maximum warning</div><div class="value">{_fmt(warning_stats.get('maximum'))} h</div></div>
  </div>
  <p class="note">Orange bars provide less than two hours of advance warning. Some cycles can cross both thresholds together, so this is a planning aid rather than a guarantee.</p>

  <h2>How quickly did performance degrade?</h2>
  <div class="stats">
    <div class="stat"><div class="label">Cycles with a rate</div><div class="value">{_fmt(degradation_stats.get('count'),0)}</div></div>
    <div class="stat"><div class="label">Average degradation</div><div class="value">{_fmt(degradation_stats.get('average'))} {escape(unit)}/day</div></div>
    <div class="stat"><div class="label">Median degradation</div><div class="value">{_fmt(degradation_stats.get('median'))} {escape(unit)}/day</div></div>
    <div class="stat"><div class="label">Minimum degradation</div><div class="value">{_fmt(degradation_stats.get('minimum'))} {escape(unit)}/day</div></div>
    <div class="stat"><div class="label">Maximum degradation</div><div class="value">{_fmt(degradation_stats.get('maximum'))} {escape(unit)}/day</div></div>
  </div>
  <p class="note">A positive degradation rate means temperature change declined during the comparable operating cycle. A negative value means it improved. The rate is a least-squares trend, not proof of fouling.</p>
  {degradation_table}

  <h2>Historian tag map</h2>
  <table>
    <thead><tr><th>Role</th><th>Tag</th><th>Server</th><th>Map</th><th>Unit</th></tr></thead>
    <tbody>{_tag_rows(summary['tags'])}</tbody>
  </table>

  <h2>Data quality and exclusions</h2>
  <table>
    <thead><tr><th>Check</th><th>Rows</th><th>Share</th></tr></thead>
    <tbody>{quality_rows_html}</tbody>
  </table>
  <p class="note">Rows are never silently deleted. See <code>analysis_data.csv</code> for <code>data_valid</code> and <code>invalid_reason</code> on every aligned timestamp.</p>

  <h2>Files in this study pack</h2>
  <ul class="files">
    <li><code>report.html</code> — this engineer-facing summary.</li>
    <li><code>analysis_data.csv</code> — aligned inputs, calculated temperature change, and exclusion reason.</li>
    <li><code>wash_events.csv</code> — every valve activation and full/partial classification.</li>
    <li><code>wash_recovery.csv</code> — before/after comparable operating-cycle pairs.</li>
    <li><code>threshold_timing.csv</code> — exact warning and cleaning timestamps by cycle.</li>
    <li><code>all_threshold_timing.csv</code> — cycle timing for every tested planning candidate.</li>
    <li><code>cycle_degradation.csv</code> — average trend within every comparable operating cycle.</li>
    <li><code>temperature_band_evidence.csv</code> — wash counts and recovery statistics by pre-wash temperature band.</li>
    <li><code>clean_threshold_candidates.csv</code> and <code>warning_threshold_candidates.csv</code> — the full candidate scans.</li>
    <li><code>summary.json</code> — machine-readable assumptions, tags, and results.</li>
    <li><code>{escape(metadata['asset_id'])}_event_study.xlsx</code> — raw historian values, visible Excel formulas, evidence tables, and Python-versus-Excel reconciliation.</li>
  </ul>
</main></div></body></html>"""
    destination = output / "report.html"
    destination.write_text(html, encoding="utf-8")
    return destination


def write_results_readme(output: Path, asset_id: str) -> None:
    text = f"""LENZ EVENT STUDY — {asset_id}

START HERE
1. Open report.html.
2. Open {asset_id}_event_study.xlsx for the raw data, formulas, event tables,
   threshold evidence, warning-time evidence, and data-quality exclusions.
3. Review the stated tags, operating-validity rules, and exclusions.
4. Use the CSV files when another analysis tool needs a machine-readable table.
5. Do not issue an operator limit until a process engineer approves the context
   and the relevant instrument/maintenance history has been checked.

WHAT THIS STUDY DOES
- Detects wash-valve activations.
- Separates full washes from short/test activations.
- Compares operating cycles immediately before and after washes.
- Scans temperature-change threshold candidates.
- Measures how long degradation takes from a planning candidate to a cleaning
  candidate.
- Summarizes wash recovery and within-cycle degradation with average, median,
  minimum, and maximum values.
- Produces a formula-driven Excel audit that reconciles key results to Python.
- Preserves every excluded row with an invalid_reason.

WHAT IT DOES NOT DO
- It does not prove fouling.
- It does not replace P&ID, maintenance, quality, or instrument review.
- It does not interpolate missing historian values.
- It does not authorize an operating change.
"""
    (output / "README.txt").write_text(text, encoding="utf-8")
