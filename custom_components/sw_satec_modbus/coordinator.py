"""Read-only polling over the connection managed by Home Assistant."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
import logging
from math import inf

from homeassistant.components.modbus import async_get_temporary_unit, async_get_unit
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from modbus_connection import (
    GatewayPathUnavailableError,
    GatewayTargetError,
    ModbusConnectionError,
    ModbusError,
    ModbusTcpParams,
    ModbusUnit,
)

from .advanced_profiles import (
    async_read_em720_identity,
    async_read_em920_identity,
    async_read_pm180_identity,
)
from .config_model import export_energy_enabled, serial_matches, stored_polling_options
from .const import (
    AUTO_FORMAT_MODELS,
    DEFAULT_POWER_SCAN_INTERVAL,
    DOMAIN,
    MODEL_NAMES,
    POWER_ONLY_MODELS,
    SUBENTRY_METER,
)
from .pm17x_profile import (
    async_read_pm172e_identity,
    async_read_pm172eh_identity,
    async_read_pm172p_identity,
    async_read_pm174_identity,
    async_read_pm175_identity,
)
from .pm335_profile import (
    async_read_em235_identity,
    async_read_pm17x_pro_identity,
    async_read_pm335_identity,
    async_read_pm335_measurement_group,
    async_read_pm335_pro_identity,
    async_read_pmu_pro_identity,
)
from .poll_metrics import GatewayPollMetrics, PollOutcome
from .profiles import (
    MeasurementGroup,
    Measurements,
    MeterIdentity,
    RegisterReader,
    UnsupportedMeterError,
    async_read_bfm_ii_identity,
    async_read_bfm036_identity,
    async_read_bfm136_identity,
    async_read_em133_identity,
    async_read_em133r_identity,
    async_read_measurement_group,
    async_read_pm130a_identity,
    async_read_pm130e_identity,
    async_read_pm130eh_identity,
    async_read_pm130p_identity,
    async_read_pm135a_identity,
    async_read_pm135e_identity,
    async_read_pm135eh_identity,
    async_read_pm135eh_standard_identity,
    async_read_pm135p_identity,
)

POWER_PILOT_INTERVAL = 10
POWER_PILOT_DURATION = 20 * 60
POWER_PILOT_MAX_METERS = 20

_LOGGER = logging.getLogger(__name__)
_FAST_PACING_MAX_UTILIZATION = 0.70
_RESPONSE_TIMEOUT = 3
_IDENTITY_INTERVAL = 900
_MAX_PRIORITY_POLLS = 4
_POLL_ERRORS = (ModbusError, OSError, ValueError)
_UNREACHABLE = (
    ModbusConnectionError,
    OSError,
    GatewayTargetError,
    GatewayPathUnavailableError,
)
_IDENTITY_READERS: dict[str, Callable[[RegisterReader], Awaitable[MeterIdentity]]] = {
    "bfm_ii": async_read_bfm_ii_identity,
    "bfm_dfr": async_read_bfm_ii_identity,
    "bfm036": async_read_bfm036_identity,
    "bfm136": async_read_bfm136_identity,
    "edl180": async_read_pm180_identity,
    "em133": async_read_em133_identity,
    "em133r": async_read_em133r_identity,
    "em235": async_read_em235_identity,
    "em720": async_read_em720_identity,
    "em920": async_read_em920_identity,
    "pm130p": async_read_pm130p_identity,
    "pm130a": async_read_pm130a_identity,
    "pm130e": async_read_pm130e_identity,
    "pm130eh": async_read_pm130eh_identity,
    "pm135": async_read_pm135eh_identity,
    "pm135p": async_read_pm135p_identity,
    "pm135a": async_read_pm135a_identity,
    "pm135e": async_read_pm135e_identity,
    "pm135eh": async_read_pm135eh_standard_identity,
    "pm172p": async_read_pm172p_identity,
    "pm172e": async_read_pm172e_identity,
    "pm172eh": async_read_pm172eh_identity,
    "pm174": async_read_pm174_identity,
    "pm175": async_read_pm175_identity,
    "pm180": async_read_pm180_identity,
    "pm17x_pro": async_read_pm17x_pro_identity,
    "pm335": async_read_pm335_identity,
    "pm335_pro": async_read_pm335_pro_identity,
    "pmu_pro": async_read_pmu_pro_identity,
}


@dataclass(frozen=True)
class MeterReading:
    """Last reported identity and current values from available groups."""

    identity: MeterIdentity
    values: Measurements


@dataclass(frozen=True)
class _FastPoll:
    """Temporary override of the priority polling interval."""

    started_at: float
    expires_at: float
    interval: int
    expires_at_utc: str


@dataclass
class _PollSlot:
    """One group with a regular deadline and bounded failure backoff."""

    interval: int
    first_at: float
    finished_at: float | None = None
    requested_at: float = inf
    retry_at: float = 0
    failures: int = 0
    error: str | None = None
    last_read: str | None = None

    def deadline(self, periodic: bool, fast: _FastPoll | None = None) -> float:
        """Calculate the next deadline without queuing missed intervals."""
        due = self.requested_at
        if self.finished_at is None:
            due = min(due, self.first_at)
        elif fast is not None:
            due = min(due, self.finished_at + fast.interval)
            if self.finished_at < fast.started_at:
                due = min(due, fast.started_at)
        elif periodic:
            due = min(due, self.finished_at + self.interval)
        return max(due, self.retry_at)

    def finish(self, now: float, error: str | None = None) -> None:
        """Schedule from completion and preserve backoff during fast polling."""
        self.finished_at = now
        self.requested_at = inf
        self.error = error
        if error is None:
            self.failures = 0
            self.retry_at = 0
            return
        self.failures += 1
        delay = min(300, max(15, self.interval) * 2 ** min(self.failures - 1, 5))
        self.retry_at = now + max(self.interval, delay)


class PowerPilotError(ValueError):
    """Explain why the gateway could not start fast polling."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _SerialMismatchError(ValueError):
    """The serial reported by this unit differs from the configured meter."""


async def async_probe_meter(
    hass: HomeAssistant, host: str, port: int, unit_id: int, profile: str
) -> MeterIdentity:
    """Check one selected unit with a temporary shared connection."""
    params = ModbusTcpParams(host=host, port=port)
    async with async_get_temporary_unit(hass, params, unit_id) as unit:
        return await _IDENTITY_READERS[profile](unit.read_holding_registers)


class MeterCoordinator(DataUpdateCoordinator[MeterReading]):
    """Publish validated groups from the gateway's shared polling loop."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        subentry: ConfigSubentry,
        unit: ModbusUnit,
        gateway_device_id: str,
        wake: Callable[[], None],
        priority: _PollSlot,
        detail: _PollSlot,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{entry.title} / {subentry.title}",
            config_entry=entry,
            always_update=False,
        )
        self.subentry = subentry
        self.unit = unit
        self.profile = subentry.data["profile"]
        self.export_energy_enabled = self.profile not in POWER_ONLY_MODELS and export_energy_enabled(
            entry.options, subentry.subentry_id
        )
        self.analog_format: str | None = None
        self.energy_format: str | None = None
        self._auto_format = self.profile in AUTO_FORMAT_MODELS
        self._format_pending = self._auto_format
        self.phases = tuple(range(1, subentry.data["phases"] + 1))
        self.gateway_device_id = gateway_device_id
        self.parent_identifier = (DOMAIN, f"meter:{subentry.subentry_id}")
        self.parent_device_id: str | None = None
        self.meter_online = False
        self.priority = priority
        self.detail = detail
        self.fast_poll: _FastPoll | None = None
        self._wake = wake
        self._identity: MeterIdentity | None = None
        self._reported_identity: MeterIdentity | None = None
        self._identity_at = 0.0
        self._values: dict[MeasurementGroup, Measurements] = {
            "priority": {},
            "detail": {},
        }

    @property
    def detail_enabled(self) -> bool:
        """Detail polling requires a verified identity."""
        return self._identity is not None

    @property
    def poll_status(self) -> str:
        """Report the current availability reason without logging raw errors."""
        if self.priority.error is not None:
            return self.priority.error
        if self.detail.error is not None:
            return self.detail.error
        if self.meter_online and self._format_pending:
            return "format_detection_pending"
        return "ok" if self.last_priority_read is not None else "waiting"

    @property
    def last_priority_read(self) -> str | None:
        """When the priority group last reported a valid measurement."""
        return self.priority.last_read

    @property
    def last_detail_read(self) -> str | None:
        """When the detail group last reported a valid measurement."""
        return self.detail.last_read

    @property
    def fast_poll_until(self) -> str | None:
        """Expiry of the current fast poll override in UTC."""
        return self.fast_poll.expires_at_utc if self.fast_poll else None

    @property
    def fast_poll_interval(self) -> int | None:
        """Interval of the current fast poll override in seconds."""
        return self.fast_poll.interval if self.fast_poll else None

    @callback
    def async_set_fast_poll(self, fast: _FastPoll | None) -> None:
        """Publish a changed fast polling override to diagnostics."""
        if self.fast_poll != fast:
            self.fast_poll = fast
            self.async_update_listeners()

    async def async_request_refresh(self) -> None:
        """Bring both groups forward through the gateway queue."""
        now = self.hass.loop.time()
        self.priority.requested_at = min(self.priority.requested_at, now)
        if self.detail.finished_at is None or now >= self.detail.finished_at + self.detail.interval:
            self.detail.requested_at = min(self.detail.requested_at, now)
        self._wake()

    async def async_poll(self, group: MeasurementGroup) -> PollOutcome:
        """Refresh one measurement group and apply failure backoff."""
        reader = self.unit.read_holding_registers
        slot = self.priority if group == "priority" else self.detail
        previous_identity = self._identity
        try:
            identity = await self._async_verify_identity(reader)
        except Exception as err:
            # Both groups depend on the same identity. Retry via the priority slot.
            self._async_invalidate_meter()
            self._async_record_error(self.priority, "identity", _identity_error(err), err)
            return _poll_error(err)

        if previous_identity is not None and previous_identity != identity:
            # Old values were decoded against a different identity or scale.
            self._values["priority"] = {}
            self._values["detail"] = {}
            self.analog_format = self.energy_format = None

        try:
            if self._auto_format:
                reading = await async_read_pm335_measurement_group(
                    reader,
                    identity,
                    phases=self.phases,
                    group=group,
                    analog_format=self.analog_format,
                    known_energy_format=self.energy_format,
                    read_energy_export=self.export_energy_enabled,
                )
                if group == "detail":
                    if self.analog_format != reading.analog_format:
                        self._values["priority"] = {}
                        if reading.analog_format is not None:
                            self.priority.requested_at = self.hass.loop.time()
                    self.analog_format = reading.analog_format
                    self.energy_format = reading.energy_format
                    self._format_pending = (
                        reading.analog_format is None or reading.energy_format is None
                    )
                self._values[group] = reading.values
            else:
                self._values[group] = await async_read_measurement_group(
                    reader,
                    identity,
                    phases=self.phases,
                    group=group,
                    read_energy_export=self.export_energy_enabled,
                )
        except Exception as err:
            self._values[group] = {}
            # A priority timeout is evidence that the unit may be offline.
            # A failed detail read leaves valid priority readings available.
            status = f"{group}_error"
            if group == "priority" and isinstance(err, _UNREACHABLE):
                self._async_invalidate_meter()
                status = "communication_error"
            self._async_record_error(slot, group, status, err)
            return _poll_error(err)

        if slot.failures:
            _LOGGER.info("%s readings recovered for %s", group.capitalize(), self.name)
        slot.finish(self.hass.loop.time())
        if self._values[group]:
            slot.last_read = datetime.now(UTC).isoformat(timespec="seconds")
        self.meter_online = True
        self._async_publish()
        if group == "priority":
            return "ok" if ("power", None) in self._values[group] else "skipped"
        return "ok" if self._values[group] else "skipped"

    async def _async_verify_identity(self, reader: RegisterReader) -> MeterIdentity:
        """Validate the installed model and check the configured physical serial."""
        if (
            self._identity is not None
            and self.hass.loop.time() - self._identity_at < _IDENTITY_INTERVAL
        ):
            return self._identity

        identity = await _IDENTITY_READERS[self.profile](reader)
        self._reported_identity = identity
        self._async_register_identity(identity)
        expected_serial = self.subentry.data.get("physical_serial")
        if expected_serial and not serial_matches(expected_serial, identity.serial_number):
            raise _SerialMismatchError(
                f"Expected serial {expected_serial}, received {identity.serial_number}"
            )
        self._identity = identity
        self._identity_at = self.hass.loop.time()
        self.meter_online = True
        return identity

    @callback
    def _async_invalidate_meter(self) -> None:
        """Clear values when the unit is unreachable or cannot be verified."""
        self._identity = None
        self._values["priority"] = {}
        self._values["detail"] = {}
        self.analog_format = self.energy_format = None
        self._format_pending = self._auto_format
        self.meter_online = False

    @callback
    def _async_record_error(
        self, slot: _PollSlot, group: str, status: str, err: Exception
    ) -> None:
        """Mark a group unavailable and log only the first failure in a run."""
        if slot.error != status:
            _LOGGER.warning(
                "Could not read %s for %s: %s",
                group,
                self.name,
                err,
                exc_info=not isinstance(err, _POLL_ERRORS),
            )
        slot.finish(self.hass.loop.time(), status)
        self._async_publish()

    @callback
    def _async_publish(self) -> None:
        """Publish values, group freshness and availability to listeners."""
        if self._reported_identity is not None:
            self.data = MeterReading(
                self._reported_identity, self._values["priority"] | self._values["detail"]
            )
        self.last_update_success = self.meter_online
        self.async_update_listeners()

    @callback
    def _async_register_identity(self, identity: MeterIdentity) -> None:
        if self.parent_device_id is None:
            return
        registry = dr.async_get(self.hass)
        device = registry.async_get(self.parent_device_id)
        if device is None:
            return
        serial = str(identity.serial_number)
        firmware = f"{identity.firmware_version} (build {identity.firmware_build})"
        if (device.serial_number, device.sw_version) != (serial, firmware):
            registry.async_update_device(
                device.id, serial_number=serial, sw_version=firmware
            )


def _identity_error(err: Exception) -> str:
    """Classify a failure while checking the meter's identity."""
    if isinstance(err, _SerialMismatchError):
        return "serial_mismatch"
    if isinstance(err, UnsupportedMeterError):
        return "model_mismatch"
    if isinstance(err, _UNREACHABLE):
        return "communication_error"
    return "identity_error"


def _poll_error(err: Exception) -> PollOutcome:
    """Classify an attempt independently of the entity availability reason."""
    if isinstance(err, TimeoutError):
        return "timeout"
    if isinstance(err, _UNREACHABLE):
        return "communication_error"
    return "data_error"


class GatewayRuntime:
    """Serialize scheduled polling across all units on this gateway."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        options = stored_polling_options(entry.options)
        self.interval = options["power_scan_interval"]
        self.detail_interval = options["detail_scan_interval"]
        self._wake = asyncio.Event()
        self._poll_task: asyncio.Task[None] | None = None
        self._metrics = GatewayPollMetrics(hass.loop.time())
        self._next_paced_poll_at = -inf
        self._pilot_override: _FastPoll | None = None
        registry = dr.async_get(hass)
        gateway = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"gateway:{entry.entry_id}")},
            manufacturer="SATEC",
            model="Modbus TCP gateway",
            name=entry.title,
        )
        params = ModbusTcpParams(host=entry.data["host"], port=entry.data["port"])
        subentries = [
            subentry
            for subentry in entry.get_subentries_of_type(SUBENTRY_METER)
            if subentry.data["profile"] in MODEL_NAMES
        ]
        self.meters: list[MeterCoordinator] = []
        for subentry in subentries:
            unit = async_get_unit(hass, entry, params, subentry.data["unit_id"])
            unit.require_timeout(_RESPONSE_TIMEOUT)
            entry.async_on_unload(partial(unit.require_timeout, None))
            self.meters.append(
                MeterCoordinator(
                    hass,
                    entry,
                    subentry,
                    unit,
                    gateway.id,
                    self._wake.set,
                    _PollSlot(self.interval, inf),
                    _PollSlot(self.detail_interval, inf),
                )
            )
        self._meters_by_id = {meter.subentry.subentry_id: meter for meter in self.meters}

    @callback
    def start(self) -> None:
        """Stagger the first reads and start the gateway's only polling task."""
        count = len(self.meters)
        if not count or self._poll_task is not None:
            return
        now = self.hass.loop.time()
        spacing = min(0.35, self.interval / count)
        for index, meter in enumerate(self.meters):
            meter.priority.first_at = now + index * spacing
            meter.detail.first_at = now + (count + index) * spacing
        self._poll_task = self.entry.async_create_background_task(
            self.hass, self._async_poll(), "SATEC gateway polling"
        )

    async def async_stop(self) -> None:
        """Stop polling before Home Assistant releases the shared units."""
        if self._poll_task is not None:
            self._poll_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None

    @property
    def fast_poll_subentry_ids(self) -> frozenset[str]:
        """Report meters with an unexpired override."""
        return frozenset(self._active_fast_polls(self.hass.loop.time()))

    def _active_fast_polls(self, now: float) -> dict[str, _FastPoll]:
        return {
            subentry_id: fast
            for subentry_id, meter in self._meters_by_id.items()
            if (fast := meter.fast_poll) is not None and fast.expires_at > now
        }

    def poll_diagnostics(self) -> dict[str, object]:
        """Return current polling targets and the gateway's measured performance."""
        now = self.hass.loop.time()
        active = self._active_fast_polls(now)
        active_fast_units = {
            self._meters_by_id[subentry_id].subentry.data["unit_id"]: fast.interval
            for subentry_id, fast in active.items()
        }
        meter_units = [meter.subentry.data["unit_id"] for meter in self.meters]
        result = self._metrics.snapshot(
            now,
            requested_power_interval=self.interval,
            detail_interval=self.detail_interval,
            active_fast_units=active_fast_units,
            meter_units=meter_units,
        )
        pilot = self._pilot_override
        pilot_count = sum(fast is pilot for fast in active.values())
        result.update(
            power_target_counts=dict(
                Counter(str(active_fast_units.get(unit, self.interval)) for unit in meter_units)
            ),
            fast_target_counts=dict(
                Counter(str(interval) for interval in active_fast_units.values())
            ),
            fast_pacing_active=(
                self.interval < DEFAULT_POWER_SCAN_INTERVAL
                or any(
                    interval < DEFAULT_POWER_SCAN_INTERVAL
                    for interval in active_fast_units.values()
                )
            ),
            fast_pacing_max_utilization=_FAST_PACING_MAX_UTILIZATION,
            power_pilot={
                "active": bool(pilot_count),
                "meter_count": pilot_count,
                "target_interval_seconds": POWER_PILOT_INTERVAL,
                "duration_seconds": POWER_PILOT_DURATION,
                "expires_at": pilot.expires_at_utc if pilot_count and pilot is not None else None,
                "max_meters": POWER_PILOT_MAX_METERS,
            },
        )
        return result

    @callback
    def start_power_pilot(self, subentry_ids: Iterable[str]) -> None:
        """Start a time-limited 10-second power pilot for up to 20 meters."""
        selected = frozenset(subentry_ids)
        if not selected:
            raise PowerPilotError("no_meters_selected")
        if len(selected) > POWER_PILOT_MAX_METERS:
            raise PowerPilotError("pilot_meter_limit")
        if not selected <= self._meters_by_id.keys():
            raise PowerPilotError("meter_selection_changed")
        active = self._active_fast_polls(self.hass.loop.time())
        if any(fast is self._pilot_override for fast in active.values()):
            raise PowerPilotError("pilot_already_active")
        if active:
            raise PowerPilotError("fast_poll_already_active")
        self._pilot_override = self.start_fast_poll(
            selected, POWER_PILOT_INTERVAL, POWER_PILOT_DURATION
        )

    @callback
    def start_fast_poll(
        self, subentry_ids: Iterable[str], interval_seconds: int, duration_seconds: int
    ) -> _FastPoll:
        """Temporarily use the selected priority interval for these meters."""
        now = self.hass.loop.time()
        if any(fast is self._pilot_override for fast in self._active_fast_polls(now).values()):
            raise PowerPilotError("pilot_already_active")
        expires_at_utc = (datetime.now(UTC) + timedelta(seconds=duration_seconds)).isoformat(
            timespec="seconds"
        )
        fast = _FastPoll(now, now + duration_seconds, interval_seconds, expires_at_utc)
        meters = [self._meters_by_id[subentry_id] for subentry_id in subentry_ids]
        for meter in meters:
            meter.async_set_fast_poll(fast)
        self._wake.set()
        return fast

    @callback
    def stop_fast_poll(self, subentry_ids: Iterable[str]) -> None:
        """Restore the configured priority polling for the selected meters."""
        meters = [self._meters_by_id[subentry_id] for subentry_id in subentry_ids]
        for meter in meters:
            meter.async_set_fast_poll(None)
        self._wake.set()

    async def _async_poll(self) -> None:
        """Favor due priority reads and reserve time for due detail reads."""
        priority_run = 0
        while True:
            now = self.hass.loop.time()
            periodic = not self.entry.pref_disable_polling
            priority_meter = detail_meter = None
            priority_due = detail_due = expires_at = inf
            pacing = self.interval < DEFAULT_POWER_SCAN_INTERVAL
            for meter in self.meters:
                fast = meter.fast_poll
                if fast is not None:
                    if fast.expires_at <= now:
                        meter.async_set_fast_poll(None)
                        fast = None
                    else:
                        expires_at = min(expires_at, fast.expires_at)
                        pacing |= fast.interval < DEFAULT_POWER_SCAN_INTERVAL
                due = meter.priority.deadline(periodic, fast)
                if due < priority_due:
                    priority_due, priority_meter = due, meter
                if not meter.detail_enabled:
                    continue
                due = meter.detail.deadline(periodic)
                if due < detail_due:
                    detail_due, detail_meter = due, meter

            if pacing and now < self._next_paced_poll_at:
                await self._async_wait(
                    min(expires_at, max(self._next_paced_poll_at, min(priority_due, detail_due)))
                )
            elif detail_meter is not None and detail_due <= now and (
                priority_due > now or priority_run >= _MAX_PRIORITY_POLLS
            ):
                priority_run = 0
                await self._async_dispatch(detail_meter, "detail")
            elif priority_meter is not None and priority_due <= now:
                priority_run = min(priority_run + 1, _MAX_PRIORITY_POLLS)
                await self._async_dispatch(priority_meter, "priority")
            else:
                await self._async_wait(min(priority_due, detail_due, expires_at))

    async def _async_dispatch(self, meter: MeterCoordinator, group: MeasurementGroup) -> None:
        """Measure a complete group and budget idle time before the next paced poll."""
        started_at = self.hass.loop.time()
        fast = meter.fast_poll
        target = fast.interval if fast is not None else meter.priority.interval
        outcome = await meter.async_poll(group)
        finished_at = self.hass.loop.time()
        elapsed = finished_at - started_at
        self._next_paced_poll_at = finished_at + elapsed * (1 / _FAST_PACING_MAX_UTILIZATION - 1)
        self._metrics.record(
            meter.subentry.data["unit_id"],
            group,
            started_at,
            finished_at,
            outcome,
            power_sample=group == "priority" and outcome == "ok",
            target_interval=target if group == "priority" else None,
        )

    async def _async_wait(self, wake_at: float) -> None:
        self._wake.clear()
        with suppress(TimeoutError):
            async with asyncio.timeout_at(wake_at if wake_at < inf else None):
                await self._wake.wait()
