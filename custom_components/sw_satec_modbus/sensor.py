"""Native Home Assistant sensors and device grouping."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import UNDEFINED, UndefinedType
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .config_model import serial_matches
from .const import DEFAULT_POWER_SCAN_INTERVAL, DOMAIN, MODEL_NAMES, POWER_ONLY_MODELS
from .coordinator import MeterCoordinator


_FAST_DIAGNOSTIC_REFRESH_SECONDS = 60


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
_TOTAL_ENERGY_IMPORT = MeterSensorDescription(
    key="energy_import",
    translation_key="energy_import",
    device_class=SensorDeviceClass.ENERGY,
    state_class=SensorStateClass.TOTAL_INCREASING,
    native_unit_of_measurement="kWh",
)
_TOTAL_ENERGY_EXPORT = MeterSensorDescription(
    key="energy_export",
    translation_key="energy_export",
    device_class=SensorDeviceClass.ENERGY,
    state_class=SensorStateClass.TOTAL_INCREASING,
    native_unit_of_measurement="kWh",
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
_DISABLED_BY_EXPORT_POLICY = "disabled_by_export_policy"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Register total and phase measurements on the physical meter."""
    registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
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
        _async_move_phase_entities(registry, entity_registry, entry.entry_id, coordinator)
        entities: list[SensorEntity] = [
            MeterMeasurement(coordinator, description, meter_info)
            for description in _INSTANTANEOUS_TOTAL_SENSORS
        ]
        export_entities: list[MeterMeasurement] = []
        if coordinator.profile not in POWER_ONLY_MODELS:
            entities.append(MeterMeasurement(coordinator, _TOTAL_ENERGY_IMPORT, meter_info))
            export_entities.append(MeterMeasurement(coordinator, _TOTAL_ENERGY_EXPORT, meter_info))
        entities.append(MeterDiagnostics(coordinator, meter_info))
        if len(coordinator.phases) == 1:
            entities.extend(
                MeterMeasurement(coordinator, description, meter_info, 1)
                for description in _PHASE_SENSORS
            )
        else:
            for phase in coordinator.phases:
                entities.extend(
                    MeterMeasurement(coordinator, description, meter_info, phase)
                    for description in _PHASE_SENSORS + _POWER_SENSORS
                )
                if coordinator.profile in _PHASE_IMPORT_MODELS:
                    entities.append(
                        MeterMeasurement(coordinator, _PHASE_ENERGY_IMPORT, meter_info, phase)
                    )
                if coordinator.profile in _PHASE_EXPORT_MODELS:
                    export_entities.append(
                        MeterMeasurement(coordinator, _PHASE_ENERGY_EXPORT, meter_info, phase)
                    )
        for sensor in export_entities:
            _async_apply_export_policy(entity_registry, sensor.unique_id, coordinator.export_energy_enabled)
        if coordinator.export_energy_enabled:
            entities.extend(export_entities)
        async_add_entities(entities, config_subentry_id=subentry_id)


@callback
def _async_apply_export_policy(
    registry: er.EntityRegistry, unique_id: str | None, enabled: bool
) -> None:
    """Disable existing export entities and restore only those disabled by this setting."""
    if unique_id is None or (entity_id := registry.async_get_entity_id("sensor", DOMAIN, unique_id)) is None:
        return
    entry = registry.async_get(entity_id)
    if entry is None:
        return

    options = dict(entry.options.get(DOMAIN, {}))
    if enabled:
        if options.pop(_DISABLED_BY_EXPORT_POLICY, False):
            if entry.disabled_by == er.RegistryEntryDisabler.INTEGRATION:
                registry.async_update_entity(entity_id, disabled_by=None)
            registry.async_update_entity_options(entity_id, DOMAIN, options or None)
    elif entry.disabled_by is None:
        options[_DISABLED_BY_EXPORT_POLICY] = True
        registry.async_update_entity_options(entity_id, DOMAIN, options)
        registry.async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION)


@callback
def _async_move_phase_entities(
    devices: dr.DeviceRegistry,
    entities: er.EntityRegistry,
    entry_id: str,
    coordinator: MeterCoordinator,
) -> None:
    """Move existing registry entries, including disabled sensors, without renaming them."""
    parent_id = coordinator.parent_device_id
    subentry_id = coordinator.subentry.subentry_id
    for phase in (1, 2, 3):
        identifier = DOMAIN, f"{coordinator.parent_identifier[1]}:l{phase}"
        child = devices.async_get_child_device_by_identifier(identifier, entry_id)
        if (
            child is None
            or child.identifiers != {identifier}
            or child.parent_device_id != parent_id
            or child.config_subentry_id != subentry_id
        ):
            continue
        # A dashboard or automation can still refer to the old device ID.
        for sensor in er.async_entries_for_device(
            entities, child.id, include_disabled_entities=True
        ):
            if (
                sensor.domain != "sensor"
                or sensor.platform != DOMAIN
                or sensor.config_entry_id != entry_id
                or sensor.config_subentry_id != subentry_id
                or not sensor.unique_id.startswith(f"{subentry_id}:l{phase}:")
            ):
                continue
            entities.async_update_entity(
                sensor.entity_id,
                device_id=parent_id,
                area_id=sensor.area_id or (child.area_id if sensor.entity_name else None),
                labels=sensor.labels | child.labels,
                disabled_by=(
                    er.RegistryEntryDisabler.USER
                    if child.disabled_by == dr.DeviceEntryDisabler.USER
                    and sensor.disabled_by == er.RegistryEntryDisabler.DEVICE
                    else UNDEFINED
                ),
            )
        if (
            not child.disabled
            and not (child.name_by_user or child.area_id or child.labels)
            and not er.async_entries_for_device(entities, child.id, include_disabled_entities=True)
        ):
            devices.async_update_child_device(child.id, disabled_by=dr.DeviceEntryDisabler.INTEGRATION)


class MeterMeasurement(CoordinatorEntity[MeterCoordinator], SensorEntity):
    """Publish one decoded measurement from a shared read."""

    _attr_has_entity_name = True
    entity_description: MeterSensorDescription

    def __init__(
        self,
        coordinator: MeterCoordinator,
        description: MeterSensorDescription,
        device_info: dr.DeviceInfo,
        phase: int | None = None,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_device_info = device_info
        self._measurement_key = description.key, phase
        location = f"l{phase}" if phase is not None else "total"
        self._attr_unique_id = f"{coordinator.subentry.subentry_id}:{location}:{description.key}"
        self._last_measurement = self.available, self.native_value

    @cached_property
    def name(self) -> str | UndefinedType | None:
        """Qualify the translated measurement name with its phase."""
        name = super().name
        phase = self._measurement_key[1]
        if phase is None:
            return name
        if not isinstance(name, str):
            name = self.entity_description.key.replace("_", " ").capitalize()
        return f"L{phase} {name}"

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

        self._last_published_attributes: dict[str, int | str | bool | None] | None = None
        self._next_timestamp_publish = 0.0

    @callback
    def _handle_coordinator_update(self) -> None:
        """Publish status changes promptly and combine fast timestamp-only updates."""
        attributes = self.extra_state_attributes
        previous = self._last_published_attributes
        if attributes == previous:
            return

        coordinator = self.coordinator
        interval = coordinator.fast_poll_interval or coordinator.priority.interval
        now = self.hass.loop.time()
        if (
            interval < DEFAULT_POWER_SCAN_INTERVAL
            and previous is not None
            and now < self._next_timestamp_publish
            and all(
                key == "last_priority_read" or value == previous.get(key)
                for key, value in attributes.items()
            )
        ):
            return
        self._last_published_attributes = attributes
        self._next_timestamp_publish = now + _FAST_DIAGNOSTIC_REFRESH_SECONDS
        self.async_write_ha_state()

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
            "format_confirmation_required": False,
            "analog_format": self.coordinator.analog_format,
            "energy_format": self.coordinator.energy_format,
            "energy_export_enabled": self.coordinator.export_energy_enabled,
            "meter_online": self.coordinator.meter_online,
            "poll_status": self.coordinator.poll_status,
            "last_priority_read": self.coordinator.last_priority_read,
            "last_detail_read": self.coordinator.last_detail_read,
            "fast_poll_until": self.coordinator.fast_poll_until,
            "fast_poll_interval": self.coordinator.fast_poll_interval,
        }
