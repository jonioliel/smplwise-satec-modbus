"""Read SATEC meter inventories from the supplied Excel layouts."""

from __future__ import annotations

from dataclasses import dataclass, replace
from io import BytesIO
from ipaddress import ip_address
from pathlib import Path
import re
from typing import Literal
from unicodedata import normalize
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

MeterKind = Literal["electricity", "hvac"]

_MAX_UPLOAD_BYTES = 16 * 1024 * 1024
_MAX_UNPACKED_BYTES = 64 * 1024 * 1024
_MAX_SHEETS = 32
_MAX_ROWS = 10_000
_MAX_COLUMNS = 64
_MODEL_HEADING = re.compile(r"מונה\s*:\s*(.+)")
_MODEL_END = re.compile(r"מיקום הלוח:|מס['׳]\s*מונה:|שם לוח:|תא:")
_ROUTE_HEADING = re.compile(r"COM\s*(\d+)", re.IGNORECASE)
_INTEGER = re.compile(r"[0-9]+")
_BIDI_MARKS = str.maketrans("", "", "\u200e\u200f\ufeff")


class WorkbookImportError(ValueError):
    """The uploaded workbook could not be read."""


@dataclass(frozen=True, slots=True)
class MeterRow:
    """One addressed row and the information needed to review its import."""

    name: str | None
    model: str | None
    endpoint: str | None
    route: str | None
    unit_id: int
    channel: int | None
    phase_count: int | None
    serial: str | None
    kind: MeterKind
    source_sheet: str
    source_row: int
    notes: str | None
    review: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ImportIssue:
    """An issue with the source file, identified by its original location."""

    source_sheet: str
    source_row: int
    code: str
    detail: str
    name: str | None = None
    unit_id: int | str | None = None


@dataclass(frozen=True, slots=True)
class WorkbookImport:
    """Preview data, including rows that need user review before import."""

    meters: tuple[MeterRow, ...]
    issues: tuple[ImportIssue, ...]


@dataclass(frozen=True, slots=True)
class _Columns:
    kind: MeterKind
    unit_id: int
    name: int
    serial: int
    channel: int | None = None
    phase_count: int | None = None
    model: int | None = None
    register: int | None = None
    notes: int | None = None


def parse_workbook(source: bytes | str | Path) -> WorkbookImport:
    """Parse a workbook without touching the gateways or executing spreadsheet formulas."""
    try:
        if isinstance(source, bytes):
            content = source
        else:
            with Path(source).open("rb") as stream:
                content = stream.read(_MAX_UPLOAD_BYTES + 1)
        if len(content) > _MAX_UPLOAD_BYTES:
            raise WorkbookImportError("workbook_too_large")
        with ZipFile(BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > _MAX_UNPACKED_BYTES:
                raise WorkbookImportError("workbook_too_large")
        book = load_workbook(BytesIO(content), read_only=True, data_only=False, keep_links=False)
        try:
            if len(book.worksheets) > _MAX_SHEETS:
                raise WorkbookImportError("workbook_too_large")
            meters: list[MeterRow] = []
            issues: list[ImportIssue] = []
            for sheet in book.worksheets:
                if sheet.sheet_state == "visible":
                    _read_sheet(sheet, meters, issues)
        finally:
            book.close()
    except WorkbookImportError:
        raise
    except (
        BadZipFile,
        InvalidFileException,
        KeyError,
        OSError,
        ParseError,
        RuntimeError,
        ValueError,
    ) as err:
        raise WorkbookImportError("invalid_workbook") from err

    return WorkbookImport(tuple(_flag_duplicates(meters, issues)), tuple(issues))


def _read_sheet(sheet, meters: list[MeterRow], issues: list[ImportIssue]) -> None:
    columns = None
    model = None
    endpoint = None
    route = None
    endpoint_column = None
    recognized_table = False

    sheet.reset_dimensions()
    rows = sheet.iter_rows(max_col=_MAX_COLUMNS, values_only=True)
    for row_number, values in enumerate(rows, 1):
        if row_number > _MAX_ROWS:
            raise WorkbookImportError("workbook_too_large")
        cells = tuple(_cell_text(value) for value in values)
        if not any(cells):
            continue

        if endpoint_column is not None:
            raw_endpoint = cells[endpoint_column]
            endpoint_column = None
            try:
                endpoint = str(ip_address(raw_endpoint))
            except ValueError:
                endpoint = None
                issues.append(
                    ImportIssue(
                        sheet.title, row_number, "invalid_endpoint", "Expected an IP address"
                    )
                )
            else:
                continue

        headings = {_header(cell): index for index, cell in enumerate(cells) if cell}
        if "כתובת ip" in headings and "gateway" in headings:
            endpoint_column = headings["כתובת ip"]
            columns = None
            model = None
            route = None
            continue

        first_cell = cells[0] or ""
        if bus_heading := _ROUTE_HEADING.fullmatch(first_cell):
            route = f"COM {int(bus_heading[1])}"
            columns = None
            model = None
            continue
        if model_heading := _MODEL_HEADING.search(first_cell):
            model = _normalize_model(_MODEL_END.split(model_heading[1], maxsplit=1)[0])
            columns = None
            continue
        if table_columns := _find_columns(headings):
            columns = table_columns
            recognized_table = True
            continue

        if columns is not None:
            meter = _parse_meter(
                cells, columns, model, endpoint, route, sheet.title, row_number, issues
            )
            if meter is not None:
                meters.append(meter)

    if not recognized_table:
        issues.append(
            ImportIssue(sheet.title, 1, "unrecognized_sheet", "Meter table header not found")
        )


def _find_columns(headings: dict[str, int]) -> _Columns | None:
    if {"add", "s/n", "שם"} <= headings.keys():
        phase_column = next(
            (index for header, index in headings.items() if header.startswith("תלת")), None
        )
        return _Columns(
            kind="electricity",
            unit_id=headings["add"],
            name=headings["שם"],
            serial=headings["s/n"],
            channel=headings.get("ערוץ"),
            phase_count=phase_column,
            notes=headings.get("הערות"),
        )
    if {"כתובת", "מספר מונה (s/n)", "שם דייר"} <= headings.keys():
        return _Columns(
            kind="hvac",
            unit_id=headings["כתובת"],
            name=headings["שם דייר"],
            serial=headings["מספר מונה (s/n)"],
            model=headings.get("סוג מונה (type)"),
            register=headings.get("מספר רגיסטר"),
            notes=headings.get("הערות"),
        )
    return None


def _parse_meter(
    cells: tuple[str | None, ...],
    columns: _Columns,
    section_model: str | None,
    endpoint: str | None,
    route: str | None,
    sheet_name: str,
    row_number: int,
    issues: list[ImportIssue],
) -> MeterRow | None:
    name = cells[columns.name]
    serial = cells[columns.serial]
    raw_unit = cells[columns.unit_id]
    unit_id = _int_cell(raw_unit)
    if unit_id is None or not 1 <= unit_id <= 247:
        if name or serial or unit_id is not None:
            code = "invalid_unit_id" if raw_unit else "missing_unit_id"
            issues.append(
                ImportIssue(
                    sheet_name,
                    row_number,
                    code,
                    "Expected a Slave ID from 1 to 247",
                    name=name,
                    unit_id=raw_unit,
                )
            )
        return None

    model = _normalize_model(_at(cells, columns.model)) or section_model
    raw_channel = _at(cells, columns.channel)
    channel = _int_cell(raw_channel)
    raw_phase = _at(cells, columns.phase_count)
    phase_count = _int_cell(raw_phase)
    notes = _at(cells, columns.notes)
    review = []
    if not name:
        review.append("missing_name")
    elif name == "שמור" or name.startswith("שמור "):
        review.append("spare")
    if not model:
        review.append("missing_model")
    if raw_channel and (channel is None or channel < 1):
        review.append("invalid_channel")
        channel = None
    elif not raw_channel and model in {"BFM-II", "BFM136"}:
        review.append("missing_channel")
    if columns.kind == "electricity" and phase_count not in (1, 3):
        review.append("invalid_phase_count" if raw_phase else "missing_phase_count")
        phase_count = None
    if columns.kind == "hvac" and not _at(cells, columns.register):
        review.append("missing_register")
    if notes:
        if "לא קיים" in notes:
            review.append("not_installed")
        elif any(status in notes for status in ("לא מחובר", "לא מחווט", "לא דלוק")):
            review.append("not_connected")
        elif any(
            status in notes
            for status in ("לא נתן לבדוק", "לא ניתן לבדוק", "להגדרה", "לא רואים צריכות")
        ):
            review.append("unverified")

    return MeterRow(
        name=name,
        model=model,
        endpoint=endpoint,
        route=route,
        unit_id=unit_id,
        channel=channel,
        phase_count=phase_count,
        serial=serial,
        kind=columns.kind,
        source_sheet=sheet_name,
        source_row=row_number,
        notes=notes,
        review=tuple(review),
    )


def _flag_duplicates(meters: list[MeterRow], issues: list[ImportIssue]) -> list[MeterRow]:
    units: dict[tuple, list[int]] = {}
    channels: dict[tuple, list[int]] = {}
    for index, meter in enumerate(meters):
        connection = (meter.endpoint or meter.source_sheet, meter.route)
        units.setdefault((*connection, meter.unit_id), []).append(index)
        if meter.model in {"BFM-II", "BFM136"} and meter.serial and meter.channel:
            key = (*connection, meter.model, meter.serial, meter.channel)
            channels.setdefault(key, []).append(index)

    for groups, code, detail in (
        (units, "duplicate_unit_id", "Slave ID appears more than once on the same route"),
        (channels, "duplicate_channel", "Channel appears more than once for the same meter serial"),
    ):
        for indexes in groups.values():
            if len(indexes) < 2:
                continue
            for index in indexes:
                meter = meters[index]
                meters[index] = replace(meter, review=(*meter.review, code))
                issues.append(
                    ImportIssue(
                        meter.source_sheet, meter.source_row, code, detail,
                        name=meter.name, unit_id=meter.unit_id,
                    )
                )
    return meters


def _cell_text(value: object) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    result = str(value).strip()
    return result or None


def _header(value: str) -> str:
    return " ".join(normalize("NFKC", value).translate(_BIDI_MARKS).casefold().split())


def _normalize_model(value: str | None) -> str | None:
    if value is None:
        return None
    model = " ".join(normalize("NFKC", value).upper().replace("С", "C").split())
    if model in {"BFM II", "BFM-II", "BFMII"}:
        return "BFM-II"
    return model or None


def _at(cells: tuple[str | None, ...], index: int | None) -> str | None:
    return cells[index] if index is not None else None


def _int_cell(value: str | None) -> int | None:
    if value and len(value) <= 10 and _INTEGER.fullmatch(value):
        return int(value)
    return None
