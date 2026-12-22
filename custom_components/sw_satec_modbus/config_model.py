"""Validation and import planning for SATEC configuration flows."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Set
from dataclasses import dataclass
from ipaddress import ip_address
import re
from typing import Any

from .const import (
    DEFAULT_DETAIL_SCAN_INTERVAL,
    DEFAULT_POWER_SCAN_INTERVAL,
    MODEL_NAMES,
)
from .workbook import MeterRow

DEFAULT_PORT = 502
EXPORT_ENERGY_ENABLED = "export_energy_enabled"
EXPORT_ENERGY_METERS = "export_energy_meters"
POWER_POLL_INTERVAL_RANGE = (5, 3600)
DETAIL_POLL_INTERVAL_RANGE = (300, 3600)
FAST_POLL_INTERVAL_RANGE = (1, 3600)
FAST_POLL_DURATION_RANGE = (1, 1440)
_POLLING_SETTINGS = {
    "power_scan_interval": (DEFAULT_POWER_SCAN_INTERVAL, POWER_POLL_INTERVAL_RANGE),
    "detail_scan_interval": (DEFAULT_DETAIL_SCAN_INTERVAL, DETAIL_POLL_INTERVAL_RANGE),
}

_WORKBOOK_PROFILES = {
    **{
        re.sub(r"[\s-]+", "", label.upper()): profile
        for profile, label in MODEL_NAMES.items()
    },
    "EM235": "em235",
    "PM130P": "pm130p",
    "PM130A": "pm130a",
    "PM130E": "pm130e",
    "PM130EH": "pm130eh",
    "PM17XPRO": "pm17x_pro",
    "PM172PRO": "pm17x_pro",
    "PM174PRO": "pm17x_pro",
    "PM175PRO": "pm17x_pro",
    "PM335": "pm335_pro",
    "PM335PRO5A": "pm335",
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


def polling_options(
    values: Mapping[str, Any], *, use_default_for_invalid: bool = False
) -> dict[str, int]:
    """Validate the normal total active power and other measurement intervals."""
    options = {}
    for field, (default, limits) in _POLLING_SETTINGS.items():
        try:
            options[field] = _integer(values, field, *limits) if field in values else default
        except ConfigurationError:
            if not use_default_for_invalid:
                raise
            options[field] = default
    return options


def stored_polling_options(values: Mapping[str, Any]) -> dict[str, int]:
    """Use safe defaults for old or invalid stored settings without rewriting them."""
    return polling_options(values, use_default_for_invalid=True)


def export_energy_enabled(options: Mapping[str, Any], subentry_id: str) -> bool:
    """Apply the gateway default and its per-meter exceptions."""
    selected = options.get(EXPORT_ENERGY_METERS)
    return options.get(EXPORT_ENERGY_ENABLED) is not False or (
        isinstance(selected, list) and subentry_id in selected
    )


def stored_export_energy_options(
    values: Mapping[str, Any], meter_ids: Set[str]
) -> dict[str, Any]:
    """Read the gateway default and retain only valid exceptions for the form."""
    selected = values.get(EXPORT_ENERGY_METERS)
    if not isinstance(selected, list):
        selected = []
    return {
        EXPORT_ENERGY_ENABLED: values.get(EXPORT_ENERGY_ENABLED) is not False,
        EXPORT_ENERGY_METERS: list(
            dict.fromkeys(
                meter_id
                for meter_id in selected
                if isinstance(meter_id, str) and meter_id in meter_ids
            )
        ),
    }


def export_energy_options(
    values: Mapping[str, Any], meter_ids: Set[str]
) -> dict[str, Any]:
    """Validate the requested export settings against the current meters."""
    enabled = values.get(EXPORT_ENERGY_ENABLED, True)
    if not isinstance(enabled, bool):
        raise ConfigurationError(EXPORT_ENERGY_ENABLED, "invalid_export_energy_setting")
    selected = values.get(EXPORT_ENERGY_METERS, [])
    if not isinstance(selected, list) or any(
        not isinstance(meter_id, str) or meter_id not in meter_ids
        for meter_id in selected
    ):
        raise ConfigurationError(EXPORT_ENERGY_METERS, "meter_selection_changed")
    return {
        EXPORT_ENERGY_ENABLED: enabled,
        EXPORT_ENERGY_METERS: list(dict.fromkeys(selected)),
    }


def fast_poll_settings(values: Mapping[str, Any]) -> tuple[int, int]:
    """Return the fast polling interval and duration in seconds."""
    interval = _integer(values, "interval_seconds", *FAST_POLL_INTERVAL_RANGE)
    duration = _integer(values, "duration_minutes", *FAST_POLL_DURATION_RANGE)
    return interval, duration * 60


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
    data = {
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
    return data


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
    name: str | None = None
    unit_id: int | str | None = None


def visible_import_issues(items: list[SkippedRow]) -> list[SkippedRow]:
    """Always reveal named exclusions and limit anonymous diagnostics."""
    named = [item for item in items if item.name]
    anonymous = [item for item in items if not item.name]
    return named + anonymous[:20]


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
        if not reasons:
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
                reasons = (f"invalid_{err.field}",)
            else:
                accepted[str(row.unit_id)] = ImportCandidate(row, data)
        if reasons:
            skipped.append(
                SkippedRow(
                    row.source_sheet,
                    row.source_row,
                    reasons,
                    row.model or "",
                    row.name,
                    row.unit_id,
                )
            )
    return accepted, sorted(skipped, key=lambda item: (item.sheet, item.row))
