"""Verify phase devices migrate without changing entity registry identities."""

from importlib.util import find_spec
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(find_spec("homeassistant"), "Home Assistant is required")
class SensorGroupingTests(unittest.IsolatedAsyncioTestCase):
    async def test_groups_phase_sensors_on_meter_and_preserves_registry_ids(self):
        from custom_components.sw_satec_modbus import sensor

        meter = SimpleNamespace(
            subentry=SimpleNamespace(subentry_id="meter", title="Main meter", data={"unit_id": 1}),
            parent_identifier=(sensor.DOMAIN, "meter:meter"),
            gateway_device_id="gateway",
            profile="pm335_pro",
            phases=(1, 2),
            last_update_success=True,
            export_energy_enabled=True,
            data=None,
        )
        entry = SimpleNamespace(entry_id="entry", runtime_data=SimpleNamespace(meters=[meter]))
        phase_identifier = (sensor.DOMAIN, "meter:meter:l1")
        phase_device = SimpleNamespace(
            id="phase-1",
            identifiers={phase_identifier},
            parent_device_id="physical-meter",
            config_subentry_id="meter",
            area_id="plant-room",
            labels={"phase-meter"},
            disabled=True,
            disabled_by=sensor.dr.DeviceEntryDisabler.USER,
        )
        old_entity = SimpleNamespace(
            entity_id="sensor.custom_voltage_name",
            unique_id="meter:l1:voltage",
            domain="sensor",
            platform=sensor.DOMAIN,
            config_entry_id="entry",
            config_subentry_id="meter",
            entity_name="Custom voltage name",
            area_id=None,
            labels={"existing"},
            disabled_by=sensor.er.RegistryEntryDisabler.DEVICE,
        )
        unrelated = SimpleNamespace(**vars(old_entity))
        unrelated.platform = "another_integration"
        unrelated.entity_id = "sensor.unrelated"
        devices = Mock()
        devices.async_get_or_create_from_info.return_value = SimpleNamespace(id="physical-meter")
        devices.async_get_child_device_by_identifier.side_effect = (
            lambda identifier, _: phase_device if identifier == phase_identifier else None
        )
        entities = Mock()
        entities.async_get_entity_id.return_value = None
        add_entities = Mock()

        with (
            patch.object(sensor.dr, "async_get", return_value=devices),
            patch.object(sensor.er, "async_get", return_value=entities),
            patch.object(
                sensor.er, "async_entries_for_device", return_value=[old_entity, unrelated]
            ) as lookup,
        ):
            await sensor.async_setup_entry(Mock(), entry, add_entities)

        lookup.assert_called_once_with(entities, "phase-1", include_disabled_entities=True)
        entities.async_update_entity.assert_called_once_with(
            old_entity.entity_id,
            device_id="physical-meter",
            area_id="plant-room",
            labels={"existing", "phase-meter"},
            disabled_by=sensor.er.RegistryEntryDisabler.USER,
        )
        devices.async_remove_device.assert_not_called()

        sensors = {entity.unique_id: entity for entity in add_entities.call_args.args[0]}
        self.assertEqual(add_entities.call_args.kwargs, {"config_subentry_id": "meter"})
        self.assertEqual(meter.parent_device_id, "physical-meter")
        self.assertTrue(
            all(
                entity.device_info["identifiers"] == {meter.parent_identifier}
                for entity in sensors.values()
            )
        )
        self.assertEqual(sensors[old_entity.unique_id].name, "L1 Voltage")
        self.assertEqual(sensors["meter:l2:voltage"].name, "L2 Voltage")
        self.assertIn("meter:total:power", sensors)

    async def test_export_policy_restores_only_entities_disabled_by_that_policy(self):
        from custom_components.sw_satec_modbus import sensor

        registry = Mock()
        entity_id = "sensor.old_returned_energy"
        unique_id = "meter:total:energy_export"
        registry.async_get_entity_id.return_value = entity_id
        entry = SimpleNamespace(options={}, disabled_by=None)
        registry.async_get.return_value = entry
        disabler = sensor.er.RegistryEntryDisabler

        sensor._async_apply_export_policy(registry, unique_id, False)
        registry.async_get_entity_id.assert_called_once_with("sensor", sensor.DOMAIN, unique_id)
        registry.async_update_entity.assert_called_once_with(entity_id, disabled_by=disabler.INTEGRATION)
        marker = registry.async_update_entity_options.call_args.args[2]

        registry.async_update_entity.reset_mock()
        entry.options = {sensor.DOMAIN: marker}
        entry.disabled_by = disabler.INTEGRATION
        sensor._async_apply_export_policy(registry, unique_id, True)
        registry.async_update_entity.assert_called_once_with(entity_id, disabled_by=None)
        registry.async_update_entity_options.assert_called_with(entity_id, sensor.DOMAIN, None)

        registry.async_update_entity.reset_mock()
        entry.disabled_by = disabler.USER
        sensor._async_apply_export_policy(registry, unique_id, True)
        registry.async_update_entity.assert_not_called()

