"""Native Home Assistant sensors and device grouping."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .config_model import serial_matches
from .const import DOMAIN, MODEL_NAMES, POWER_ONLY_MODELS
from .coordinator import MeterCoordinator


@dataclass(frozen=True, kw_only=True)
class MeterSensorDescription(SensorEntityDescription):
    """An instantaneous measurement or accumulated energy counter."""

    native_unit_of_measurement: str
    state_class: SensorStateClass = SensorStateClass.MEASUREMENT


_PHASE_SENSORS = (
    MeterSensorDescription(
        key="voltage", device_class=SensorDeviceClass.VOLTAGE, native_unit_of_measurement="V"
    ),
    MeterSensorDescription(
        key="current", device_class=SensorDeviceClass.CURRENT, native_unit_of_measurement="A"
    ),
)
_POWER_SENSORS = (
    MeterSensorDescription(
        key="power", device_class=SensorDeviceClass.POWER, native_unit_of_measurement="W"
    ),
    MeterSensorDescription(
        key="reactive_power",
        device_class=SensorDeviceClass.REACTIVE_POWER,
        native_unit_of_measurement="var",
    ),
    MeterSensorDescription(
        key="apparent_power",
        device_class=SensorDeviceClass.APPARENT_POWER,
        native_unit_of_measurement="VA",
    ),
    MeterSensorDescription(
        key="power_factor",
        device_class=SensorDeviceClass.POWER_FACTOR,
        native_unit_of_measurement="%",
    ),
)
_INSTANTANEOUS_TOTAL_SENSORS = _POWER_SENSORS + (
    MeterSensorDescription(
        key="frequency",
        device_class=SensorDeviceClass.FREQUENCY,
        native_unit_of_measurement="Hz",
    ),
)
_TOTAL_ENERGY_SENSORS = (
    MeterSensorDescription(
        key="energy_import",
        translation_key="energy_import",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement="kWh",
    ),
    MeterSensorDescription(
        key="energy_export",
        translation_key="energy_export",
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement="kWh",
    ),
)
_PHASE_ENERGY_IMPORT = MeterSensorDescription(
    key="energy_import",
    translation_key="energy_import",
    device_class=SensorDeviceClass.ENERGY,
    state_class=SensorStateClass.TOTAL_INCREASING,
    native_unit_of_measurement="kWh",
    entity_registry_enabled_default=False,
)
_PHASE_ENERGY_EXPORT = MeterSensorDescription(
    key="energy_export",
    translation_key="energy_export",
    device_class=SensorDeviceClass.ENERGY,
    state_class=SensorStateClass.TOTAL_INCREASING,
    native_unit_of_measurement="kWh",
    entity_registry_enabled_default=False,
)
_PHASE_IMPORT_MODELS = {
    "em133",
    "em133r",
    "em235",
    "pm130e",
    "pm130eh",
    "pm135",
    "pm135e",
    "pm135eh",
    "pm172e",
    "pm172eh",
    "pm174",
    "pm175",
    "pm17x_pro",
    "pm335",
    "pm335_pro",
}
_PHASE_EXPORT_MODELS = {"em133", "em133r"}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Register one meter device with optional phase child devices."""
    registry = dr.async_get(hass)
    for coordinator in entry.runtime_data.meters:
        subentry_id = coordinator.subentry.subentry_id
        meter_info = dr.DeviceInfo(
            identifiers={coordinator.parent_identifier},
            name=coordinator.subentry.title,
            manufacturer="SATEC",
            model=MODEL_NAMES[coordinator.profile],
            via_device_id=coordinator.gateway_device_id,
        )
        parent = registry.async_get_or_create_from_info(
            config_entry_id=entry.entry_id,
            config_subentry_id=subentry_id,
            device_info=meter_info,
        )
        coordinator.parent_device_id = parent.id
        totals = _INSTANTANEOUS_TOTAL_SENSORS
        if coordinator.profile not in POWER_ONLY_MODELS:
            totals += _TOTAL_ENERGY_SENSORS
        entities: list[SensorEntity] = [
            MeterMeasurement(coordinator, description, meter_info)
            for description in totals
        ]
        entities.append(MeterDiagnostics(coordinator, meter_info))
        if len(coordinator.phases) == 1:
            entities.extend(
                MeterMeasurement(coordinator, description, meter_info, 1)
                for description in _PHASE_SENSORS
            )
        else:
            for phase in coordinator.phases:
                phase_info = dr.ChildDeviceInfo(
                    identifiers={(DOMAIN, f"{coordinator.parent_identifier[1]}:l{phase}")},
                    name=f"L{phase}",
                    parent_device_id=parent.id,
                )
                entities.extend(
                    MeterMeasurement(coordinator, description, phase_info, phase)
                    for description in _PHASE_SENSORS + _POWER_SENSORS
                )
                if coordinator.profile in _PHASE_IMPORT_MODELS:
                    entities.append(
                        MeterMeasurement(coordinator, _PHASE_ENERGY_IMPORT, phase_info, phase)
                    )
                if coordinator.profile in _PHASE_EXPORT_MODELS:
                    entities.append(
                        MeterMeasurement(coordinator, _PHASE_ENERGY_EXPORT, phase_info, phase)
                    )
        async_add_entities(entities, config_subentry_id=subentry_id)


class MeterMeasurement(CoordinatorEntity[MeterCoordinator], SensorEntity):
    """Publish one decoded measurement from a shared read."""

    _attr_has_entity_name = True
    entity_description: MeterSensorDescription

    def __init__(
        self,
        coordinator: MeterCoordinator,
        description: MeterSensorDescription,
        device_info: dr.DeviceInfo | dr.ChildDeviceInfo,
        phase: int | None = None,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_device_info = device_info
        self._measurement_key = description.key, phase
        location = f"l{phase}" if phase is not None else "total"
        self._attr_unique_id = f"{coordinator.subentry.subentry_id}:{location}:{description.key}"
        self._last_measurement = self.available, self.native_value

    @callback
    def _handle_coordinator_update(self) -> None:
        """Write this sensor only when its own value or availability changes."""
        measurement = self.available, self.native_value
        if measurement != self._last_measurement:
            self._last_measurement = measurement
            self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """An incomplete or failed read cannot be used as a numeric sample."""
        reading = self.coordinator.data
        return super().available and reading is not None and self._measurement_key in reading.values

    @property
    def native_value(self) -> float | None:
        """Return the decoded measurement in its declared native unit."""
        reading = self.coordinator.data
        return reading.values.get(self._measurement_key) if reading is not None else None


class MeterDiagnostics(CoordinatorEntity[MeterCoordinator], SensorEntity):
    """Expose the Modbus address and configuration used for a logical meter."""

    _attr_has_entity_name = True
    _attr_translation_key = "modbus_unit"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_available = True

    def __init__(self, coordinator: MeterCoordinator, device_info: dr.DeviceInfo) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.subentry.subentry_id}:modbus_unit"
        self._attr_device_info = device_info
        self._config = coordinator.subentry.data
        self._attr_native_value = str(self._config["unit_id"])

    @property
    def available(self) -> bool:
        """Configuration metadata is available even when the meter is offline."""
        return True

    @property
    def extra_state_attributes(self) -> dict[str, int | str | bool | None]:
        """Expose configuration and last verified meter identity for diagnostics."""
        reading = self.coordinator.data
        expected = self._config.get("physical_serial")
        serial = str(reading.identity.serial_number) if reading is not None else None
        matches = None
        if expected and reading is not None:
            matches = serial_matches(expected, reading.identity.serial_number)
        return {
            "unit_id": self._config["unit_id"],
            "channel": self._config.get("channel"),
            "route": self._config.get("route"),
            "phase_count": self._config["phases"],
            "profile": self._config["profile"],
            "expected_serial_number": expected,
            "reported_serial_number": serial,
            "serial_matches": matches,
            "format_confirmation_required": self.coordinator.format_confirmation_required,
            "meter_online": self.coordinator.meter_online,
            "poll_status": self.coordinator.poll_status,
            "last_priority_read": self.coordinator.last_priority_read,
            "last_detail_read": self.coordinator.last_detail_read,
            "fast_poll_until": self.coordinator.fast_poll_until,
            "fast_poll_interval": self.coordinator.fast_poll_interval,
        }
