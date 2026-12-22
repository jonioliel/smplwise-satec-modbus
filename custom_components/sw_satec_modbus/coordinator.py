"""Read-only polling over the connection managed by Home Assistant."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
import logging

from homeassistant.components.modbus import async_get_temporary_unit, async_get_unit
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from modbus_connection import ModbusError, ModbusTcpParams, ModbusUnit

from .config_model import serial_matches
from .const import DEFAULT_SCAN_INTERVAL, DOMAIN, MODEL_NAMES, SUBENTRY_METER
from .profiles import (
    MeterIdentity,
    RegisterReader,
    async_read_bfm_ii_identity,
    async_read_bfm136_identity,
    async_read_electrical_measurements,
    async_read_pm135eh_identity,
)

_LOGGER = logging.getLogger(__name__)
_IDENTITY_READERS: dict[str, Callable[[RegisterReader], Awaitable[MeterIdentity]]] = {
    "bfm_ii": async_read_bfm_ii_identity,
    "bfm136": async_read_bfm136_identity,
    "pm135": async_read_pm135eh_identity,
}
MeasurementKey = tuple[str, int | None]


@dataclass(frozen=True)
class MeterReading:
    """One complete and validated measurement cycle."""

    identity: MeterIdentity
    values: dict[MeasurementKey, float]


async def _async_probe(
    hass: HomeAssistant, host: str, port: int, unit_id: int, profile: str
) -> MeterIdentity:
    """Check one selected unit with a temporary shared connection."""
    params = ModbusTcpParams(host=host, port=port)
    async with async_get_temporary_unit(hass, params, unit_id) as unit:
        return await _IDENTITY_READERS[profile](unit.read_holding_registers)


async def async_probe_bfm_ii(
    hass: HomeAssistant, host: str, port: int, unit_id: int
) -> MeterIdentity:
    """Verify a BFM II identity on the configured Modbus TCP route."""
    return await _async_probe(hass, host, port, unit_id, "bfm_ii")


async def async_probe_bfm136(
    hass: HomeAssistant, host: str, port: int, unit_id: int
) -> MeterIdentity:
    """Verify a BFM136 identity on the configured Modbus TCP route."""
    return await _async_probe(hass, host, port, unit_id, "bfm136")


async def async_probe_pm135(
    hass: HomeAssistant, host: str, port: int, unit_id: int
) -> MeterIdentity:
    """Verify a PM135EH-5 identity on the configured Modbus TCP route."""
    return await _async_probe(hass, host, port, unit_id, "pm135")


class MeterCoordinator(DataUpdateCoordinator[MeterReading]):
    """Fetch one meter independently so failures never invalidate its neighbors."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        subentry: ConfigSubentry,
        unit: ModbusUnit,
        gateway_device_id: str,
        poll_interval: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{entry.title} / {subentry.title}",
            config_entry=entry,
            update_interval=timedelta(seconds=poll_interval),
            always_update=False,
        )
        self.subentry = subentry
        self.unit = unit
        self.profile = subentry.data["profile"]
        self.phases = tuple(range(1, subentry.data["phases"] + 1))
        self.gateway_device_id = gateway_device_id
        self.parent_identifier = (DOMAIN, f"meter:{subentry.subentry_id}")
        self.parent_device_id: str | None = None
        self._identity: MeterIdentity | None = None
        self._identity_at = 0.0
        self._failures = 0
        self._poll_interval = poll_interval

    async def _async_update_data(self) -> MeterReading:
        reader = self.unit.read_holding_registers
        now = self.hass.loop.time()
        try:
            identity = self._identity
            if identity is None or now - self._identity_at >= 900:
                identity = await _IDENTITY_READERS[self.profile](reader)
                self._identity = identity
                self._identity_at = now
            expected_serial = self.subentry.data.get("physical_serial")
            if expected_serial and not serial_matches(expected_serial, identity.serial_number):
                # Show the actual serial in diagnostics without attributing energy
                # to this logical meter until its physical mapping is verified.
                self._identity = None
                values = {}
            else:
                values = await async_read_electrical_measurements(
                    reader, identity, phases=self.phases
                )
        except (ModbusError, OSError, ValueError) as err:
            self._identity = None
            self._failures += 1
            retry = max(
                self._poll_interval,
                min(300, self._poll_interval * 2 ** min(self._failures - 1, 4)),
            )
            raise UpdateFailed(str(err), retry_after=retry) from err

        self._failures = 0
        self._async_register_identity(identity)
        return MeterReading(identity, values)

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


class GatewayRuntime:
    """Own the shared units and per-meter coordinators for one config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.interval = entry.options.get("scan_interval", DEFAULT_SCAN_INTERVAL)
        registry = dr.async_get(hass)
        gateway = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, f"gateway:{entry.entry_id}")},
            manufacturer="SATEC",
            model="Modbus TCP gateway",
            name=entry.title,
        )
        params = ModbusTcpParams(host=entry.data["host"], port=entry.data["port"])
        self.meters = [
            MeterCoordinator(
                hass,
                entry,
                subentry,
                async_get_unit(hass, entry, params, subentry.data["unit_id"]),
                gateway.id,
                self.interval,
            )
            for subentry in entry.get_subentries_of_type(SUBENTRY_METER)
            if subentry.data["profile"] in MODEL_NAMES
        ]

    @callback
    def start(self) -> None:
        """Spread initial requests across the polling window."""
        count = len(self.meters)
        if not count:
            return
        spacing = min(0.35, self.interval / count)
        for index, meter in enumerate(self.meters):
            self.entry.async_create_background_task(
                self.hass, self._async_prime(meter, index * spacing), "SATEC initial read"
            )

    async def _async_prime(self, meter: MeterCoordinator, delay: float) -> None:
        if delay:
            await asyncio.sleep(delay)
        await meter.async_refresh()
