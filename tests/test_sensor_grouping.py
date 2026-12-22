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

