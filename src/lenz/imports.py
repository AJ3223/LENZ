from __future__ import annotations

import csv
from dataclasses import dataclass
import hashlib
import math
import re
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence
from uuid import uuid4

from dateutil import parser as date_parser

from .live_ip21 import PLANT_TIME_ZONE
from .config import (
    MAX_IMPORT_FIELDS,
    MAX_IMPORT_SOURCE_ROWS,
    MAX_IMPORT_VALUES,
)
from .models import ImportedRow, TagIdentity, TransientImport


ALLOWED_QUALITY_SUFFIXES = {".csv", ".tsv", ".txt", ".xls", ".xlsx", ".xlsm"}
ALLOWED_MAINTENANCE_SUFFIXES = ALLOWED_QUALITY_SUFFIXES | {".parquet"}
ALLOWED_DATA_SUFFIXES = ALLOWED_MAINTENANCE_SUFFIXES
QUALITY_TIME_ALIASES = (
    "sampled date",
    "sample date",
    "sampling date",
    "sample time",
    "result time",
    "timestamp",
    "date time",
    "datetime",
    "date",
)
MAINTENANCE_TIME_ALIASES = (
    "open timestamp",
    "opened",
    "opened at",
    "created at",
    "open time",
    "start time",
    "report date",
    "event time",
    "timestamp",
    "date",
)
DATA_TIME_ALIASES = tuple(
    dict.fromkeys((*QUALITY_TIME_ALIASES, *MAINTENANCE_TIME_ALIASES))
)
_NUMERIC_DATE_RE = re.compile(
    r"(?:\b\d{4}[-/.]\d{1,2}[-/.]\d{1,2}\b|"
    r"\b\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}\b|"
    r"\b\d{8}\b)"
)
_NAMED_DATE_RE = re.compile(
    r"(?i)(?:\b\d{1,2}[\s-]+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|"
    r"apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|"
    r"oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)[\s,-]+\d{2,4}\b|"
    r"\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|"
    r"nov(?:ember)?|dec(?:ember)?)[\s-]+\d{1,2},?[\s-]+\d{2,4}\b)"
)
UNKNOWN_UNIT_DISPLAY = "unknown \u2013 verify"


@dataclass(frozen=True)
class ImportFieldReview:
    """One source field as shown in the pre-import review."""

    source_column: str
    display_name: str
    unit: str
    detected_type: str
    populated_count: int
    sample_values: tuple[str, ...]
    default_include: bool
    identifier_like: bool = False
    constant: bool = False


@dataclass(frozen=True)
class ImportReview:
    """Read-only workbook/file summary used before values enter a study."""

    path: Path
    kind: str
    headers: tuple[str, ...]
    timestamp_column: str
    fields: tuple[ImportFieldReview, ...]
    source_rows: int
    usable_source_rows: int
    skipped_date_rows: int
    duplicate_rows: int
    duplicate_timestamp_rows: int


@dataclass(frozen=True)
class ImportSelection:
    """User-approved settings passed from review into the in-memory import."""

    kind: str
    timestamp_column: str
    included_columns: tuple[str, ...]
    aliases: Mapping[str, str]
    units: Mapping[str, str]


@dataclass(frozen=True)
class _ImportTable:
    headers: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]
    excel_epoch: datetime | None = None

    def __len__(self) -> int:
        return len(self.rows)


def _kind_label(kind: str) -> str:
    return {
        "data": "Data",
        "quality": "Quality",
        "maintenance": "Maintenance",
        "manual": "Manual",
    }.get(kind, kind.title())


def _header_key(value: Any) -> str:
    text = "" if value is None else str(value)
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def _clean_headers(values: list[Any]) -> list[str]:
    headers: list[str] = []
    used: set[str] = set()
    for index, value in enumerate(values):
        base = ("" if value is None else str(value)).strip() or f"Column {index + 1}"
        candidate = base
        suffix = 0
        while candidate.casefold() in used:
            suffix += 1
            candidate = f"{base}.{suffix}"
        used.add(candidate.casefold())
        headers.append(candidate)
    return headers


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    return str(value).strip()


def _normalize_table(
    raw_headers: Sequence[Any],
    raw_rows: Iterable[Sequence[Any]],
    *,
    limit: int | None,
    excel_epoch: datetime | None = None,
) -> _ImportTable:
    headers = tuple(_clean_headers(list(raw_headers)))
    if not headers:
        raise ValueError("The file does not contain a header row.")
    rows: list[tuple[Any, ...]] = []
    for raw_row in raw_rows:
        row = tuple(raw_row[: len(headers)])
        if len(row) < len(headers):
            row += ("",) * (len(headers) - len(row))
        if all(not _cell_text(value) for value in row):
            continue
        rows.append(row)
        if limit is not None and len(rows) >= limit:
            break
    return _ImportTable(
        headers=headers,
        rows=tuple(rows),
        excel_epoch=excel_epoch,
    )


def _text_encoding(path: Path) -> str:
    with path.open("rb") as handle:
        sample = handle.read(65_536)
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            sample.decode(encoding)
        except UnicodeDecodeError:
            continue
        return encoding
    return "utf-8-sig"


def _read_delimited_table(path: Path, *, limit: int | None) -> _ImportTable:
    encoding = _text_encoding(path)
    with path.open("r", encoding=encoding, newline="") as handle:
        sample = handle.read(65_536)
        handle.seek(0)
        if path.suffix.casefold() == ".tsv":
            dialect: csv.Dialect | str = "excel-tab"
        else:
            try:
                dialect = csv.Sniffer().sniff(sample, delimiters=",\t;|")
            except csv.Error:
                dialect = "excel"
        reader = csv.reader(handle, dialect)
        headers = next(reader, None)
        if headers is None:
            raise ValueError("The file is empty.")
        return _normalize_table(headers, reader, limit=limit)


def _read_openxml_table(path: Path, *, limit: int | None) -> _ImportTable:
    from openpyxl import load_workbook

    workbook = load_workbook(
        path,
        read_only=True,
        data_only=True,
    )
    try:
        sheet = workbook.active
        rows = sheet.iter_rows(values_only=True)
        headers = next(rows, None)
        if headers is None:
            raise ValueError("The workbook's first sheet is empty.")
        return _normalize_table(
            headers,
            rows,
            limit=limit,
            excel_epoch=workbook.epoch,
        )
    finally:
        workbook.close()


def _read_legacy_excel_table(path: Path, *, limit: int | None) -> _ImportTable:
    import xlrd

    workbook = xlrd.open_workbook(path, on_demand=True)
    try:
        if not workbook.sheet_names():
            raise ValueError("The workbook does not contain any sheets.")
        sheet = workbook.sheet_by_index(0)
        if sheet.nrows == 0:
            raise ValueError("The workbook's first sheet is empty.")

        def values() -> Iterator[tuple[Any, ...]]:
            for row_index in range(1, sheet.nrows):
                output: list[Any] = []
                for cell in sheet.row(row_index):
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        output.append(
                            xlrd.xldate_as_datetime(cell.value, workbook.datemode)
                        )
                    elif cell.ctype in {
                        xlrd.XL_CELL_EMPTY,
                        xlrd.XL_CELL_BLANK,
                        xlrd.XL_CELL_ERROR,
                    }:
                        output.append("")
                    elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                        output.append(bool(cell.value))
                    else:
                        output.append(cell.value)
                yield tuple(output)

        return _normalize_table(
            tuple(cell.value for cell in sheet.row(0)),
            values(),
            limit=limit,
            excel_epoch=(
                datetime(1904, 1, 1)
                if workbook.datemode
                else datetime(1899, 12, 30)
            ),
        )
    finally:
        workbook.release_resources()


def _read_parquet_table(path: Path, *, limit: int | None) -> _ImportTable:
    import duckdb

    connection = duckdb.connect(":memory:")
    try:
        sql = "SELECT * FROM read_parquet(?)"
        parameters: list[Any] = [str(path)]
        if limit is not None:
            sql += " LIMIT ?"
            parameters.append(limit)
        cursor = connection.execute(sql, parameters)
        headers = tuple(description[0] for description in cursor.description)
        rows = cursor.fetchall()
        return _normalize_table(headers, rows, limit=limit)
    finally:
        connection.close()


def _read_table(path: Path, kind: str, *, limit: int | None = None) -> _ImportTable:
    suffix = path.suffix.casefold()
    if kind == "quality":
        allowed = ALLOWED_QUALITY_SUFFIXES
    elif kind in {"data", "maintenance"}:
        allowed = ALLOWED_DATA_SUFFIXES
    else:
        raise ValueError("Import type must be data.")
    if suffix not in allowed:
        choices = ", ".join(sorted(allowed))
        raise ValueError(f"{_kind_label(kind)} import accepts: {choices}.")
    try:
        if suffix == ".parquet":
            return _read_parquet_table(path, limit=limit)
        if suffix in {".xlsx", ".xlsm"}:
            return _read_openxml_table(path, limit=limit)
        if suffix == ".xls":
            return _read_legacy_excel_table(path, limit=limit)
        else:
            return _read_delimited_table(path, limit=limit)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Could not read {path.name}: {exc}") from exc


def infer_timestamp_column(headers: list[str], kind: str) -> str | None:
    if kind == "quality":
        aliases = QUALITY_TIME_ALIASES
    elif kind == "maintenance":
        aliases = MAINTENANCE_TIME_ALIASES
    else:
        aliases = DATA_TIME_ALIASES
    by_key = {_header_key(header): header for header in headers}
    for alias in aliases:
        if alias in by_key:
            return by_key[alias]
    for header in headers:
        key = _header_key(header)
        if "time" in key or "date" in key:
            return header
    return None


def _excel_serial_datetime(
    value: Any,
    *,
    epoch: datetime | None = None,
) -> datetime | None:
    """Convert a plausible Excel day serial into a naive date/time."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        serial = float(value)
    else:
        text = _cell_text(value)
        if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", text):
            return None
        try:
            serial = float(text)
        except ValueError:
            return None
    # Keep short year-like strings (for example, "2026") available to the
    # normal date parser while accepting modern Excel dates with or without a
    # fractional time component.
    if not math.isfinite(serial) or serial < 10_000 or serial >= 2_958_466:
        return None
    try:
        from openpyxl.utils.datetime import CALENDAR_WINDOWS_1900, from_excel

        converted = from_excel(serial, epoch=epoch or CALENDAR_WINDOWS_1900)
    except (OverflowError, TypeError, ValueError):
        return None
    return converted if isinstance(converted, datetime) else None


def _parse_timestamp(
    value: Any,
    *,
    excel_epoch: datetime | None = None,
) -> tuple[datetime, datetime] | None:
    try:
        if isinstance(value, datetime):
            original = value
        elif isinstance(value, date):
            original = datetime.combine(value, time())
        else:
            text = _cell_text(value)
            if not text:
                return None
            original = _excel_serial_datetime(value, epoch=excel_epoch)
            if original is None:
                if not (
                    _NUMERIC_DATE_RE.search(text)
                    or _NAMED_DATE_RE.search(text)
                ):
                    return None
                original = date_parser.parse(text, fuzzy=False)
    except Exception:  # noqa: BLE001
        return None
    if original.tzinfo is not None:
        original = original.astimezone(PLANT_TIME_ZONE).replace(tzinfo=None)
    # Live LENZ reads use a one-minute interval. Match one-time context
    # rows to that same visible minute so cross-source conditions are useful.
    aligned = original.replace(second=0, microsecond=0)
    return aligned, original


def _number(value: Any) -> float | None:
    text = ("" if value is None else str(value)).strip()
    if not text:
        return None
    if "," in text:
        if not re.fullmatch(
            r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d*)?(?:[eE][+-]?\d+)?",
            text,
        ):
            return None
        text = text.replace(",", "")
    try:
        number = float(text)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def infer_field_unit(header: str) -> str:
    """Infer only units explicitly stated by the source-column heading."""
    text = str(header or "").strip()
    if re.search(r"(?i)(?:^|[^a-z])ph(?:$|[^a-z])", text):
        return "pH"
    if re.search(r"(?i)(?:^|[^a-z])apha(?:$|[^a-z])", text):
        return "APHA"
    if "%" in text or re.search(r"(?i)\b(?:percent|pct)\b", text):
        return "%"
    return ""


def _identifier_like_header(header: str) -> bool:
    key = _header_key(header)
    tokens = set(key.split())
    return (
        key in {
            "id",
            "id numeric",
            "identifier",
            "record id",
            "result id",
            "sample id",
            "sampling point",
            "sample point",
            "tank number",
            "laboratory id",
            "lab id",
        }
        or "identifier" in tokens
        or ("id" in tokens and not tokens.intersection({"acid", "fluid"}))
    )


def _review_samples(values: Sequence[str], *, limit: int = 3) -> tuple[str, ...]:
    samples: list[str] = []
    seen: set[str] = set()
    for value in values:
        key = value.casefold()
        if key in seen:
            continue
        seen.add(key)
        samples.append(value)
        if len(samples) >= limit:
            break
    return tuple(samples)


def review_import(
    path: Path,
    kind: str,
    *,
    timestamp_column: str | None = None,
) -> ImportReview:
    """Inspect an entire source file without changing or importing it."""
    table = _read_table(path, kind, limit=MAX_IMPORT_SOURCE_ROWS + 1)
    if len(table) > MAX_IMPORT_SOURCE_ROWS:
        raise ValueError(
            f"{_kind_label(kind)} imports are limited to "
            f"{MAX_IMPORT_SOURCE_ROWS:,} source rows."
        )
    headers = list(table.headers)
    selected_timestamp = timestamp_column or infer_timestamp_column(headers, kind)
    if not selected_timestamp:
        selected_timestamp = headers[0]
    if selected_timestamp not in headers:
        raise ValueError("Choose a timestamp column that exists in the source file.")

    indexes = {header: index for index, header in enumerate(headers)}
    timestamp_index = indexes[selected_timestamp]
    accepted_rows: list[tuple[Any, ...]] = []
    original_timestamps: list[datetime] = []
    skipped_date_rows = 0
    for row in table.rows:
        parsed = _parse_timestamp(
            row[timestamp_index],
            excel_epoch=table.excel_epoch,
        )
        if parsed is None:
            skipped_date_rows += 1
            continue
        accepted_rows.append(row)
        original_timestamps.append(parsed[1])

    normalized_rows = [tuple(_cell_text(value) for value in row) for row in table.rows]
    duplicate_rows = len(normalized_rows) - len(set(normalized_rows))
    duplicate_timestamp_rows = len(original_timestamps) - len(set(original_timestamps))

    fields: list[ImportFieldReview] = []
    for header in headers:
        if header == selected_timestamp:
            continue
        values = [
            _cell_text(row[indexes[header]])
            for row in accepted_rows
            if _cell_text(row[indexes[header]])
        ]
        numeric_count = sum(_number(value) is not None for value in values)
        if values and numeric_count == len(values):
            detected_type = "Numeric"
        elif numeric_count:
            detected_type = "Mixed"
        else:
            detected_type = "Text"
        constant = len(accepted_rows) > 1 and bool(values) and len(set(values)) == 1
        identifier_like = _identifier_like_header(header)
        fields.append(
            ImportFieldReview(
                source_column=header,
                display_name=header,
                unit=infer_field_unit(header),
                detected_type=detected_type,
                populated_count=len(values),
                sample_values=_review_samples(values),
                default_include=bool(values) and not identifier_like and not constant,
                identifier_like=identifier_like,
                constant=constant,
            )
        )
    return ImportReview(
        path=path,
        kind=kind,
        headers=tuple(headers),
        timestamp_column=selected_timestamp,
        fields=tuple(fields),
        source_rows=len(table),
        usable_source_rows=len(accepted_rows),
        skipped_date_rows=skipped_date_rows,
        duplicate_rows=duplicate_rows,
        duplicate_timestamp_rows=duplicate_timestamp_rows,
    )


def preview_import(path: Path, kind: str) -> tuple[list[str], str | None, list[dict[str, str]]]:
    table = _read_table(path, kind, limit=5)
    headers = list(table.headers)
    preview = [
        {
            header: _cell_text(row[index])
            for index, header in enumerate(headers)
        }
        for row in table.rows[:5]
    ]
    return headers, infer_timestamp_column(headers, kind), preview


def load_transient_import(
    path: Path,
    kind: str,
    *,
    timestamp_column: str | None = None,
    included_columns: Iterable[str] | None = None,
    aliases: Mapping[str, str] | None = None,
    units: Mapping[str, str] | None = None,
) -> TransientImport:
    if kind not in {"data", "quality", "maintenance"}:
        raise ValueError("Import type must be data.")
    table = _read_table(
        path,
        kind,
        limit=MAX_IMPORT_SOURCE_ROWS + 1,
    )
    if len(table) > MAX_IMPORT_SOURCE_ROWS:
        raise ValueError(
            f"{_kind_label(kind)} imports are limited to "
            f"{MAX_IMPORT_SOURCE_ROWS:,} source rows."
        )
    headers = list(table.headers)
    timestamp_column = timestamp_column or infer_timestamp_column(headers, kind)
    if not timestamp_column or timestamp_column not in headers:
        raise ValueError("Choose the column that contains the date and time.")
    import_id = uuid4().hex[:12]
    source_hash = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:8]
    prefix = {
        "quality": "Quality",
        "maintenance": "Maintenance",
        "data": "Imported",
    }[kind]
    available_data_headers = [
        header for header in headers if header != timestamp_column
    ]
    if included_columns is None:
        data_headers = available_data_headers
    else:
        requested = tuple(included_columns)
        unknown = [header for header in requested if header not in available_data_headers]
        if unknown:
            raise ValueError(
                "Selected fields are not present in the source file: "
                + ", ".join(dict.fromkeys(unknown))
            )
        data_headers = list(dict.fromkeys(requested))
    if not data_headers:
        raise ValueError("Choose at least one populated field to import.")
    if len(data_headers) > MAX_IMPORT_FIELDS:
        raise ValueError(
            f"{_kind_label(kind)} imports are limited to "
            f"{MAX_IMPORT_FIELDS:,} data fields."
        )
    if len(table) * len(data_headers) > MAX_IMPORT_VALUES:
        raise ValueError(
            "This data file has too many row/field values to keep safely "
            "in memory. Reduce it to at most "
            f"{MAX_IMPORT_VALUES:,} row/field values."
        )
    header_indexes = {header: index for index, header in enumerate(headers)}
    timestamp_index = header_indexes[timestamp_column]
    accepted_rows: list[tuple[tuple[Any, ...], datetime, datetime]] = []
    skipped_source_rows = 0
    for source_row in table.rows:
        parsed = _parse_timestamp(
            source_row[timestamp_index],
            excel_epoch=table.excel_epoch,
        )
        if parsed is None:
            skipped_source_rows += 1
            continue
        aligned, original = parsed
        accepted_rows.append((source_row, aligned, original))
    if not accepted_rows:
        raise ValueError(
            f"No usable dates were found in the {timestamp_column!r} column."
        )

    alias_values = dict(aliases or {})
    unit_values = dict(units or {})
    invalid_mapping_headers = (
        set(alias_values) | set(unit_values)
    ) - set(available_data_headers)
    if invalid_mapping_headers:
        raise ValueError(
            "Field settings refer to unavailable source columns: "
            + ", ".join(sorted(invalid_mapping_headers))
        )
    display_names = {
        header: re.sub(r"\s+", " ", alias_values.get(header, header)).strip()
        for header in data_headers
    }
    blank_aliases = [header for header, value in display_names.items() if not value]
    if blank_aliases:
        raise ValueError(
            "Every selected field needs a display name: "
            + ", ".join(blank_aliases)
        )
    display_name_keys = [value.casefold() for value in display_names.values()]
    if len(display_name_keys) != len(set(display_name_keys)):
        raise ValueError("Selected field display names must be unique.")

    normalized_units = {
        header: (
            ""
            if str(
                unit_values[header]
                if header in unit_values
                else infer_field_unit(header)
            ).strip().casefold()
            == UNKNOWN_UNIT_DISPLAY.casefold()
            else str(
                unit_values[header]
                if header in unit_values
                else infer_field_unit(header)
            ).strip()
        )
        for header in data_headers
    }
    numeric_by_header = {header: True for header in data_headers}
    populated_headers: set[str] = set()
    for source_row, _aligned, _original in accepted_rows:
        for header in data_headers:
            text = _cell_text(source_row[header_indexes[header]])
            if not text:
                continue
            populated_headers.add(header)
            if _number(text) is None:
                numeric_by_header[header] = False
    tag_by_header = {
        header: TagIdentity(
            tag=f"{prefix}: {display_names[header]}",
            server=f"Imported {prefix}",
            map_name=f"{path.stem} [{source_hash}]",
            description=(
                f"{prefix} column {header!r} from {path.name}; "
                "matched to live data by minute."
            ),
            units=normalized_units[header],
            source_kind=kind,
            import_id=import_id,
            numeric=numeric_by_header[header],
        )
        for header in data_headers
        if header in populated_headers
    }
    tags = tuple(tag_by_header.values())
    rows: list[ImportedRow] = []
    for source_row, aligned, original in accepted_rows:
        for header, identity in tag_by_header.items():
            text = _cell_text(source_row[header_indexes[header]])
            if not text:
                continue
            rows.append(
                ImportedRow(
                    time_stamp=aligned,
                    identity=identity,
                    value_text=text,
                    value_num=_number(text),
                    source_time=original,
                )
            )
    if not rows:
        raise ValueError("The file did not contain any usable values beside its timestamp.")
    return TransientImport(
        import_id=import_id,
        kind=kind,
        name=path.name,
        original_path=str(path),
        timestamp_column=timestamp_column,
        source_rows=len(accepted_rows),
        tags=tags,
        rows=tuple(rows),
        skipped_source_rows=skipped_source_rows,
    )


def build_manual_import(
    entries: Iterable[tuple[Any, Any, Any]],
    *,
    name: str | None = None,
) -> TransientImport:
    """Build one in-memory import from repeatable date/header/value entries."""
    normalized: list[tuple[datetime, datetime, str, str, str]] = []
    header_names: dict[str, str] = {}
    values_by_header: dict[str, list[str]] = {}
    for row_number, (date_value, header_value, raw_value) in enumerate(entries, start=1):
        header = re.sub(
            r"\s+", " ", "" if header_value is None else str(header_value)
        ).strip()
        value_text = ("" if raw_value is None else str(raw_value)).strip()
        if not header:
            raise ValueError(f"Manual row {row_number} needs a header.")
        if not value_text:
            raise ValueError(f"Manual row {row_number} needs a value.")
        parsed = _parse_timestamp(date_value)
        if parsed is None:
            raise ValueError(
                f"Manual row {row_number} has an invalid date/time. "
                "Use YYYY-MM-DD HH:MM[:SS]."
            )
        aligned, original = parsed
        header_key = header.casefold()
        header_names.setdefault(header_key, header)
        values_by_header.setdefault(header_key, []).append(value_text)
        normalized.append(
            (aligned, original, header_key, header_names[header_key], value_text)
        )
    if not normalized:
        raise ValueError("Add at least one manual date, header, and value.")
    if len(normalized) > MAX_IMPORT_SOURCE_ROWS:
        raise ValueError(
            f"Manual data is limited to {MAX_IMPORT_SOURCE_ROWS:,} entries."
        )
    if len(header_names) > MAX_IMPORT_FIELDS:
        raise ValueError(
            f"Manual data is limited to {MAX_IMPORT_FIELDS:,} headers."
        )

    import_id = uuid4().hex[:12]
    display_name = (name or "").strip() or f"Manual entry {datetime.now():%Y-%m-%d %H:%M:%S}"
    tags = tuple(
        TagIdentity(
            tag=f"Manual: {header_names[key]}",
            server="Manual Entry",
            map_name=f"{display_name} [{import_id[:8]}]",
            description="Manually entered value; matched to historian data by minute.",
            source_kind="manual",
            import_id=import_id,
            numeric=all(_number(value) is not None for value in values_by_header[key]),
        )
        for key in header_names
    )
    tag_by_key = {
        tag.tag.removeprefix("Manual: ").casefold(): tag
        for tag in tags
    }
    rows = tuple(
        ImportedRow(
            time_stamp=aligned,
            identity=tag_by_key[header_key],
            value_text=value_text,
            value_num=_number(value_text),
            source_time=original,
        )
        for aligned, original, header_key, _header, value_text in normalized
    )
    return TransientImport(
        import_id=import_id,
        kind="manual",
        name=display_name,
        original_path="",
        timestamp_column="Date",
        source_rows=len(normalized),
        tags=tags,
        rows=rows,
    )


def transient_import_entries(
    item: TransientImport,
) -> list[tuple[str, str, str]]:
    """Return editable date/header/value rows for an imported dataset."""
    entries: list[tuple[str, str, str]] = []
    for row in item.rows:
        _prefix, separator, header = row.identity.tag.partition(": ")
        entries.append(
            (
                row.source_time.strftime("%Y-%m-%d %H:%M:%S"),
                header if separator else row.identity.tag,
                row.value_text,
            )
        )
    return entries


def rebuild_transient_import(
    item: TransientImport,
    entries: Iterable[tuple[Any, Any, Any]],
    *,
    name: str | None = None,
) -> TransientImport:
    """Rebuild an imported or manual dataset after row-level edits."""
    normalized: list[tuple[datetime, datetime, str, str, str]] = []
    header_names: dict[str, str] = {}
    values_by_header: dict[str, list[str]] = {}
    for row_number, (date_value, header_value, raw_value) in enumerate(entries, start=1):
        header = re.sub(
            r"\s+", " ", "" if header_value is None else str(header_value)
        ).strip()
        value_text = ("" if raw_value is None else str(raw_value)).strip()
        if not header:
            raise ValueError(f"Data row {row_number} needs a header.")
        if not value_text:
            raise ValueError(f"Data row {row_number} needs a value.")
        parsed = _parse_timestamp(date_value)
        if parsed is None:
            raise ValueError(
                f"Data row {row_number} has an invalid date/time. "
                "Use YYYY-MM-DD HH:MM[:SS]."
            )
        aligned, original = parsed
        header_key = header.casefold()
        header_names.setdefault(header_key, header)
        values_by_header.setdefault(header_key, []).append(value_text)
        normalized.append(
            (aligned, original, header_key, header_names[header_key], value_text)
        )
    if not normalized:
        raise ValueError("Keep at least one date, header, and value.")
    if len(normalized) > MAX_IMPORT_VALUES:
        raise ValueError(
            f"Editable data is limited to {MAX_IMPORT_VALUES:,} values."
        )
    if len(header_names) > MAX_IMPORT_FIELDS:
        raise ValueError(
            f"Editable data is limited to {MAX_IMPORT_FIELDS:,} headers."
        )

    display_name = (name or "").strip() or item.name
    prefix = {
        "quality": "Quality",
        "maintenance": "Maintenance",
        "data": "Imported",
        "manual": "Manual",
        "event": "Event",
    }.get(item.kind, "Imported")
    default_server = {
        "quality": "Imported Quality",
        "maintenance": "Imported Maintenance",
        "data": "Imported Imported",
        "manual": "Manual Entry",
        "event": "Event",
    }.get(item.kind, "Imported Data")
    existing_by_header = {}
    for tag in item.tags:
        _tag_prefix, separator, header = tag.tag.partition(": ")
        existing_by_header[(header if separator else tag.tag).casefold()] = tag

    tags: list[TagIdentity] = []
    for header_key in header_names:
        existing = existing_by_header.get(header_key)
        tags.append(
            TagIdentity(
                tag=f"{prefix}: {header_names[header_key]}",
                server=existing.server if existing else default_server,
                map_name=(
                    existing.map_name
                    if existing
                    else f"{display_name} [{item.import_id[:8]}]"
                ),
                area=existing.area if existing else "",
                description=(
                    existing.description
                    if existing
                    else "User-edited imported value; matched to historian data by minute."
                ),
                units=existing.units if existing else "",
                source_kind=item.kind,
                import_id=item.import_id,
                numeric=(
                    item.kind != "event"
                    and all(
                        _number(value) is not None
                        for value in values_by_header[header_key]
                    )
                ),
            )
        )
    tag_by_key = {
        tag.tag.partition(": ")[2].casefold(): tag
        for tag in tags
    }
    rows = tuple(
        ImportedRow(
            time_stamp=aligned,
            identity=tag_by_key[header_key],
            value_text=value_text,
            value_num=_number(value_text),
            source_time=original,
        )
        for aligned, original, header_key, _header, value_text in normalized
    )
    return TransientImport(
        import_id=item.import_id,
        kind=item.kind,
        name=display_name,
        original_path=item.original_path,
        timestamp_column=item.timestamp_column,
        source_rows=len(normalized),
        tags=tuple(tags),
        rows=rows,
    )
