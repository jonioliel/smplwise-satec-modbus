"""Validation and import planning for SATEC configuration flows."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Set
from dataclasses import dataclass
from ipaddress import ip_address
import re
from typing import Any

from .const import MODEL_NAMES
from .workbook import MeterRow

DEFAULT_PORT = 502

_WORKBOOK_PROFILES = {
    "BFMII": "bfm_ii",
    "BFM136": "bfm136",
    "PM135EH5": "pm135",
}
_INACTIVE_ROWS = frozenset({"spare", "not_installed", "not_connected"})
_WORKBOOK_BLOCKERS = frozenset(
    {
        *_INACTIVE_ROWS,
        "missing_name",
        "missing_model",
        "missing_phase_count",
        "invalid_phase_count",
        "invalid_channel",
        "duplicate_channel",
        "duplicate_unit_id",
    }
)
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


class ConfigurationError(ValueError):
    """Convert model validation into a translatable form error."""

    def __init__(self, field: str, code: str) -> None:
        super().__init__(code)
        self.field = field
        self.code = code


def normalize_host(value: str) -> str:
    """Normalize an IP literal or host name entered independently of its port."""
    host = value.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        return str(ip_address(host))
    except ValueError:
        pass

    try:
        host = host.removesuffix(".").encode("idna").decode("ascii").lower()
    except UnicodeError as err:
        raise ConfigurationError("host", "invalid_host") from err
    if (
        not host
        or len(host) > 253
        or re.fullmatch(r"[0-9.]+", host)
        or not all(_HOST_LABEL.fullmatch(label) for label in host.split("."))
    ):
        raise ConfigurationError("host", "invalid_host")
    return host


def _integer(
    values: Mapping[str, Any], field: str, minimum: int, maximum: int
) -> int:
    value = values[field]
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not minimum <= value <= maximum
        or value % 1
    ):
        raise ConfigurationError(field, "invalid_integer")
    return int(value)


def gateway_data(values: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Return the Gateway display name and normalized ConfigEntry data."""
    name = values["name"].strip()
    if not name:
        raise ConfigurationError("name", "invalid_name")
    return name, {
        "host": normalize_host(values["host"]),
        "port": _integer(values, "port", 1, 65535),
    }


def scan_interval(values: Mapping[str, Any]) -> int:
    """Return the configured polling interval in seconds."""
    return _integer(values, "scan_interval", 5, 3600)


def endpoint_key(data: Mapping[str, Any]) -> str:
    """Identify the TCP connection independently from the gateway name."""
    host = data["host"]
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{data['port']}"


def serial_matches(expected: str, reported: int) -> bool:
    """Compare an inventory serial without treating leading zeroes as a mismatch."""
    return (expected.lstrip("0") or "0") == str(reported)


def meter_data(values: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a manually entered or imported meter to subentry data."""
    name = values["name"].strip()
    if not name:
        raise ConfigurationError("name", "invalid_name")
    profile = values["profile"]
    if profile not in MODEL_NAMES:
        raise ConfigurationError("profile", "unsupported_profile")
    return {
        "name": name,
        "profile": profile,
        "unit_id": _integer(values, "unit_id", 1, 247),
        "phases": _integer(values, "phases", 1, 3),
        "physical_serial": (values.get("physical_serial") or "").strip() or None,
        "route": (values.get("route") or "").strip() or None,
        "channel": (
            _integer(values, "channel", 1, 247)
            if values.get("channel") is not None
            else None
        ),
    }


@dataclass(frozen=True)
class ImportCandidate:
    """One workbook row that the user can select for import."""

    row: MeterRow
    data: dict[str, Any]


@dataclass(frozen=True)
class SkippedRow:
    """One workbook row or parsing issue shown in the import preview."""

    sheet: str
    row: int
    reasons: tuple[str, ...]
    detail: str = ""


def workbook_source(endpoint: str | None) -> str:
    """Group rows by the endpoint written in the workbook."""
    if endpoint:
        try:
            return normalize_host(endpoint)
        except ConfigurationError:
            return endpoint.strip()
    return ""


def plan_import(
    rows: tuple[MeterRow, ...], source: str, existing_units: Set[int]
) -> tuple[dict[str, ImportCandidate], list[SkippedRow]]:
    """Classify only the chosen source and keep pollable units unambiguous."""
    source_rows = [row for row in rows if workbook_source(row.endpoint) == source]
    active_units = Counter(
        row.unit_id for row in source_rows if not _INACTIVE_ROWS.intersection(row.review)
    )
    accepted: dict[str, ImportCandidate] = {}
    skipped: list[SkippedRow] = []
    for row in source_rows:
        profile = _WORKBOOK_PROFILES.get(
            re.sub(r"[\s-]+", "", (row.model or "").upper())
        )
        reasons = tuple(code for code in row.review if code in _WORKBOOK_BLOCKERS)
        if row.kind != "electricity":
            reasons = (*reasons, "unsupported_hvac")
        elif profile is None:
            reasons = (*reasons, "unsupported_profile")
        if row.unit_id in existing_units:
            reasons = (*reasons, "existing_unit")
        if active_units[row.unit_id] > 1 and "duplicate_unit_id" not in reasons:
            reasons = (*reasons, "duplicate_unit_id")
        if not row.name and "missing_name" not in reasons:
            reasons = (*reasons, "missing_name")
        if row.phase_count is None and "missing_phase_count" not in reasons:
            reasons = (*reasons, "missing_phase_count")
        if reasons:
            skipped.append(
                SkippedRow(row.source_sheet, row.source_row, reasons, row.model or "")
            )
            continue

        try:
            data = meter_data(
                {
                    "name": row.name,
                    "profile": profile,
                    "unit_id": row.unit_id,
                    "phases": row.phase_count,
                    "physical_serial": row.serial,
                    "route": row.route,
                    "channel": row.channel,
                }
            )
        except ConfigurationError as err:
            skipped.append(
                SkippedRow(row.source_sheet, row.source_row, (f"invalid_{err.field}",))
            )
            continue
        accepted[str(row.unit_id)] = ImportCandidate(row, data)
    return accepted, sorted(skipped, key=lambda item: (item.sheet, item.row))
