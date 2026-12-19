"""File readers that retain headings, raw text and source coordinates."""

import csv
import io
import os
import re
import selectors
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from decimal import Decimal
from pathlib import Path
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import openpyxl
import polars as pl
import xlrd
from charset_normalizer import from_bytes
from openpyxl.cell.rich_text import CellRichText
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula
from pydantic import BaseModel, ConfigDict, Field
from xlrd.biffh import XLRDError

from .storage import Document, Problem

type CellValue = (
    str
    | bool
    | int
    | float
    | Decimal
    | date
    | clock_time
    | timedelta
    | CellRichText
    | ArrayFormula
    | DataTableFormula
    | None
)

MAX_ROWS = int(os.getenv("PLANNING_MAX_ROWS", "500000"))
MAX_COLUMNS = int(os.getenv("PLANNING_MAX_COLUMNS", "256"))
MAX_EXPANDED_BYTES = int(os.getenv("PLANNING_MAX_EXPANDED_BYTES", "160000000"))
READ_TIMEOUT = float(os.getenv("PLANNING_READ_TIMEOUT", "30"))


class ReadSettings(BaseModel):
    """Explicit file dialect and worksheet selection."""

    model_config = ConfigDict(extra="forbid")
    encoding: str | None = None
    delimiter: str = Field(",", min_length=1, max_length=1)
    quote: str = Field('"', min_length=1, max_length=1)
    header_row: int = Field(1, ge=1)
    header_rows: list[int] | None = None
    first_data_row: int | None = Field(None, ge=1)
    range: str | None = None
    decimal: str = "."
    thousands: str | None = None


def _text(value: CellValue) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime) and value.time() == datetime.min.time():
        return value.date().isoformat()
    if isinstance(value, date | datetime):
        return value.isoformat()
    return str(value)


def _frame(headers: list[str], rows: Sequence[tuple[int, int, Sequence[CellValue]]]) -> tuple[pl.DataFrame, Document]:
    if not headers or len(headers) > MAX_COLUMNS or len(rows) > MAX_ROWS:
        raise Problem(422, "invalid_selection", "The selection is empty or exceeds its row or column limit.")
    counts = Counter(headers)
    names = [
        f"column_{index}" if counts[value] > 1 or not value or value.startswith("_source_") else value
        for index, value in enumerate(headers, 1)
    ]
    if len(set(names)) != len(names):
        names = [f"column_{index}" for index in range(1, len(headers) + 1)]
    if not rows:
        raise Problem(422, "empty_selection", "The selection has no data records.")
    values = []
    for record, line, cells in rows:
        if len(cells) != len(names):
            raise Problem(
                422, "malformed_record", f"Record {record}, starting on line {line}, has an incorrect field count."
            )
        values.append([*map(_text, cells), record, line])
    schema = [(column, pl.String) for column in names] + [("_source_record", pl.Int64), ("_source_line", pl.Int64)]
    frame = pl.DataFrame(values, schema=schema, orient="row")
    return frame, {
        "headers": [{"id": key, "heading": label} for key, label in zip(names, headers, strict=True)],
        "row_count": frame.height,
        "sample_rows": frame.head(10).to_dicts(),
        "warnings": [],
    }


def _csv(text: str, settings: ReadSettings, null_marker: str | None = None) -> tuple[pl.DataFrame, Document]:
    reader = csv.reader(
        io.StringIO(text, newline=""), delimiter=settings.delimiter, quotechar=settings.quote, strict=True
    )
    headers = []
    rows = []
    record = 0
    line = 1
    deadline = time.monotonic() + READ_TIMEOUT
    try:
        while True:
            line = reader.line_num + 1
            cells = next(reader, None)
            if cells is None:
                break
            record += 1
            if record % 1024 == 0 and time.monotonic() > deadline:
                raise Problem(422, "read_timeout", "CSV parsing exceeded the processing time limit.")
            if record == settings.header_row:
                headers = cells
            elif record > settings.header_row and cells:
                rows.append((record, line, [None if cell == null_marker else cell for cell in cells]))
                if len(rows) > MAX_ROWS:
                    raise Problem(413, "row_limit", "The selected input exceeds the row limit.")
    except csv.Error as error:
        raise Problem(422, "malformed_record", f"CSV starting on line {line}: {error}") from error
    return _frame(headers, rows)


def _decode(data: bytes, encoding: str | None) -> str:
    if encoding is None:
        encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        try:
            return data.decode(encoding)
        except UnicodeError as error:
            match = from_bytes(data).best()
            suggestion = match.encoding if match else "unknown"
            raise Problem(
                422, "confirm_encoding", f"Confirm the file encoding. Detected candidate: {suggestion}."
            ) from error
    try:
        return data.decode(encoding)
    except (UnicodeError, LookupError) as error:
        raise Problem(422, "invalid_encoding", f"The file cannot be read using {encoding}.") from error


def _access(data: bytes, command: list[str]) -> bytes:
    with tempfile.TemporaryDirectory(prefix="planning-access-") as directory:
        source = Path(directory) / "source.mdb"
        source.write_bytes(data)
        argv = [str(source) if argument == "{file}" else argument for argument in command]
        try:
            deadline = time.monotonic() + 20
            with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
                stdout = process.stdout
                assert stdout is not None
                output = bytearray()
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(stdout, selectors.EVENT_READ)
                        while selector.select(max(0, deadline - time.monotonic())):
                            chunk = os.read(stdout.fileno(), 65536)
                            if not chunk:
                                break
                            output.extend(chunk)
                            if len(output) > MAX_EXPANDED_BYTES:
                                raise Problem(
                                    413, "expanded_size", "The Access export exceeds the expanded size limit."
                                )
                            if time.monotonic() >= deadline:
                                raise subprocess.TimeoutExpired(argv, 20)
                        else:
                            raise subprocess.TimeoutExpired(argv, 20)
                    if process.wait(timeout=max(0, deadline - time.monotonic())):
                        raise subprocess.CalledProcessError(process.returncode, argv)
                finally:
                    if process.poll() is None:
                        process.kill()
                return bytes(output)
        except (OSError, subprocess.SubprocessError) as error:
            raise Problem(
                422, "access_read_failed", "MDB Tools could not read the selected Access file or table."
            ) from error


def _xlsx(data: bytes, part: str, settings: ReadSettings) -> tuple[pl.DataFrame, Document]:
    with ZipFile(io.BytesIO(data)) as archive:
        if sum(member.file_size for member in archive.infolist()) > MAX_EXPANDED_BYTES:
            raise Problem(413, "expanded_size", "The workbook exceeds the expanded size limit.")
    deadline = time.monotonic() + READ_TIMEOUT
    workbook = openpyxl.load_workbook(io.BytesIO(data), data_only=True, keep_links=False)
    formula_book = None
    try:
        sheet = workbook[part]
        left, top, right, bottom = (
            range_boundaries(settings.range) if settings.range else (1, 1, sheet.max_column, sheet.max_row)
        )
        if left is None or top is None or right is None or bottom is None:
            raise Problem(422, "invalid_range", "Use a bounded worksheet cell range.")
        if (right - left + 1) > MAX_COLUMNS or (bottom - top + 1) > MAX_ROWS:
            raise Problem(413, "selection_limit", "The worksheet selection exceeds the row or column limit.")
        header_rows = settings.header_rows or [settings.header_row]
        headers = []
        for column in range(left, right + 1):
            labels = []
            for row in header_rows:
                cell = sheet.cell(row, column)
                for merged in sheet.merged_cells:
                    if cell.coordinate in merged:
                        cell = sheet.cell(merged.min_row, merged.min_col)
                        break
                if cell.value is not None:
                    labels.append(str(cell.value))
            headers.append("_".join(labels))
        rows = []
        formula_book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
        first = max(top, settings.first_data_row or max(header_rows) + 1)
        formula_rows = formula_book[part].iter_rows(min_row=first, max_row=bottom, min_col=left, max_col=right)
        missing_formula = []
        display_values = {}
        for row, formulas in enumerate(formula_rows, first):
            if time.monotonic() > deadline:
                raise Problem(422, "read_timeout", "Worksheet parsing exceeded the processing time limit.")
            cells = []
            for column, formula in enumerate(formulas, left):
                cell = sheet.cell(row, column)
                value = cell.value
                if formula.data_type == "f" and value is None:
                    missing_formula.append(cell.coordinate)
                if isinstance(value, int | float) and int(value) == value and set(cell.number_format or "") == {"0"}:
                    original = value
                    value = str(int(value)).zfill(len(cell.number_format))
                    display_values.setdefault(row, {})[get_column_letter(column)] = original
                cells.append(value)
            if any(cell is not None for cell in cells) or any(formula.data_type == "f" for formula in formulas):
                rows.append((row, row, cells))
        frame, info = _frame(headers, rows)
        info["visibility"] = sheet.sheet_state
        if missing_formula:
            info["warnings"] = [
                {"code": "missing_formula_cache", "count": len(missing_formula), "cells": missing_formula[:20]}
            ]
        if display_values:
            import json

            frame = frame.with_columns(
                pl.Series(
                    "_source_excel_numeric",
                    [
                        json.dumps(display_values[row]) if row in display_values else None
                        for row in frame["_source_line"]
                    ],
                    dtype=pl.String,
                )
            )
        return frame, info
    finally:
        workbook.close()
        if formula_book is not None:
            formula_book.close()


def _xls(data: bytes, part: str, settings: ReadSettings) -> tuple[pl.DataFrame, Document]:
    deadline = time.monotonic() + READ_TIMEOUT
    workbook = xlrd.open_workbook(file_contents=data, on_demand=True, formatting_info=True)
    try:
        sheet = workbook.sheet_by_name(part)
        left, top, right, bottom = (
            range_boundaries(settings.range) if settings.range else (1, 1, sheet.ncols, sheet.nrows)
        )
        if (
            (left is None or top is None or right is None or bottom is None)
            or right > sheet.ncols
            or bottom > sheet.nrows
        ):
            raise Problem(422, "invalid_range", "Use a bounded range within the worksheet.")
        if right - left + 1 > MAX_COLUMNS or bottom - top + 1 > MAX_ROWS:
            raise Problem(413, "selection_limit", "The worksheet selection exceeds the row or column limit.")
        header_rows = settings.header_rows or [settings.header_row]
        headers = []
        for column in range(left - 1, right):
            labels = []
            for row in header_rows:
                value = sheet.cell_value(row - 1, column)
                for first_row, last_row, first_col, last_col in sheet.merged_cells:
                    if first_row <= row - 1 < last_row and first_col <= column < last_col:
                        value = sheet.cell_value(first_row, first_col)
                        break
                if value != "":
                    labels.append(str(value))
            headers.append("_".join(labels))
        rows = []
        masked = {}
        for index in range(max(top, settings.first_data_row or max(header_rows) + 1) - 1, bottom):
            if time.monotonic() > deadline:
                raise Problem(422, "read_timeout", "Worksheet parsing exceeded the processing time limit.")
            cells = []
            for column in range(left - 1, right):
                cell = sheet.cell(index, column)
                value = cell.value
                if cell.ctype == xlrd.XL_CELL_DATE and isinstance(value, int | float):
                    value = xlrd.xldate_as_datetime(value, workbook.datemode)
                elif cell.ctype == xlrd.XL_CELL_NUMBER and isinstance(value, int | float) and int(value) == value:
                    format_key = workbook.xf_list[sheet.cell_xf_index(index, column)].format_key
                    spec = workbook.format_map.get(format_key)
                    if spec and set(spec.format_str) == {"0"}:
                        masked.setdefault(index + 1, {})[get_column_letter(column + 1)] = value
                        value = str(int(value)).zfill(len(spec.format_str))
                cells.append(None if value == "" else value)
            if any(cell is not None for cell in cells):
                rows.append((index + 1, index + 1, cells))
        frame, info = _frame(headers, rows)
        info["visibility"] = {0: "visible", 1: "hidden", 2: "veryHidden"}.get(sheet.visibility, "unknown")
        if masked:
            import json

            frame = frame.with_columns(
                pl.Series(
                    "_source_excel_numeric",
                    [json.dumps(masked[row]) if row in masked else None for row in frame["_source_line"]],
                    dtype=pl.String,
                )
            )
        return frame, info
    finally:
        workbook.release_resources()


def parts(name: str, data: bytes) -> tuple[str, list[str]]:
    """Enumerate parts using the format declared by the filename."""
    extension = Path(name).suffix.lower()
    try:
        if extension == ".csv":
            return "csv", ["csv"]
        if extension == ".xlsx":
            with ZipFile(io.BytesIO(data)) as archive:
                if sum(member.file_size for member in archive.infolist()) > MAX_EXPANDED_BYTES:
                    raise Problem(413, "expanded_size", "The workbook exceeds the expanded size limit.")
            workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            try:
                return "xlsx", workbook.sheetnames
            finally:
                workbook.close()
        if extension == ".xls":
            workbook = xlrd.open_workbook(file_contents=data, on_demand=True)
            try:
                return "xls", workbook.sheet_names()
            finally:
                workbook.release_resources()
        if extension in {".mdb", ".accdb"}:
            return extension[1:], _access(data, ["mdb-tables", "-1", "{file}"]).decode().splitlines()
    except (BadZipFile, KeyError, ValueError, XLRDError) as error:
        raise Problem(422, "invalid_file", "The file could not be read as its declared format.") from error
    raise Problem(415, "unsupported_format", "Supported file types are CSV, XLSX, XLS, MDB and ACCDB.")


def read(data: bytes, kind: str, part: str, settings: ReadSettings) -> tuple[pl.DataFrame, Document]:
    """Read one selected part without executing spreadsheet formulas."""
    if kind == "csv":
        return _csv(_decode(data, settings.encoding), settings)
    if kind == "xlsx":
        return _xlsx(data, part, settings)
    if kind == "xls":
        return _xls(data, part, settings)

    # Export twice with different markers so a literal equal to one marker
    # remains distinguishable from an Access NULL.
    markers = [f"planning_null_{uuid4().hex}" for _ in range(2)]
    outputs = []
    for marker in markers:
        exported = _access(
            data, ["mdb-export", "-D", "%Y-%m-%d", "-T", "%Y-%m-%dT%H:%M:%S", "-0", marker, "{file}", part]
        )
        outputs.append(_csv(exported.decode(), ReadSettings(), marker))
    first, first_info = outputs[0]
    second, _ = outputs[1]
    if first.schema != second.schema or first.shape != second.shape:
        raise Problem(422, "unstable_access_export", "The two Access exports do not describe the same table.")
    columns = []
    for name in first.columns:
        columns.append(first[name].fill_null(second[name]) if first[name].null_count() else first[name])
    resolved = pl.DataFrame(columns)
    metadata = _access(
        data, ["mdb-schema", "-T", part, "--no-indexes", "--no-relations", "{file}", "postgres"]
    ).decode()
    if re.search(r'(?im)^\s*"[^"]+"\s+(?:BYTEA|BLOB|OLE|ATTACHMENT|COMPLEX)\b', metadata):
        raise Problem(422, "unsupported_access_type", "The Access part contains unsupported binary or complex fields.")
    first_info["column_metadata"] = metadata
    first_info["sample_rows"] = resolved.head(10).to_dicts()
    return resolved, first_info
