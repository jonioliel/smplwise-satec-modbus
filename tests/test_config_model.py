"""Exercise import planning and routing without connecting to meters."""

from dataclasses import replace
import unittest

from custom_components.sw_satec_modbus.config_model import (
    ConfigurationError,
    gateway_data,
    plan_import,
    serial_matches,
)
from custom_components.sw_satec_modbus.workbook import MeterRow

_METER = MeterRow(
    name="Example meter",
    model="BFM-II",
    endpoint="192.0.2.1",
    route="COM 4",
    unit_id=21,
    channel=1,
    phase_count=3,
    serial="000021",
    kind="electricity",
    source_sheet="Meters",
    source_row=7,
    notes=None,
)


class ConfigModelTests(unittest.TestCase):
    def test_other_route_cannot_hide_duplicate_behind_unsupported_model(self):
        other_route = replace(_METER, model="PM175", route="COM 5", source_row=9)

        candidates, skipped = plan_import((_METER, other_route), "192.0.2.1", set())

        self.assertEqual(candidates, {})
        self.assertEqual([item.row for item in skipped], [7, 9])
        self.assertTrue(all("duplicate_unit_id" in item.reasons for item in skipped))

    def test_repeat_import_keeps_existing_units_and_other_endpoints_out(self):
        new_meter = replace(_METER, model="PM135EH-5", unit_id=22, source_row=8)
        offsite_meter = replace(new_meter, endpoint="192.0.2.2")

        candidates, skipped = plan_import(
            (_METER, new_meter, offsite_meter), "192.0.2.1", {21}
        )

        self.assertEqual(list(candidates), ["22"])
        self.assertEqual(candidates["22"].data["profile"], "pm135")
        self.assertEqual(candidates["22"].data["physical_serial"], "000021")
        self.assertEqual(skipped[0].reasons, ("existing_unit",))

    def test_serial_comparison_accepts_inventory_padding(self):
        self.assertTrue(serial_matches("000021", 21))
        self.assertFalse(serial_matches("000020", 21))

    def test_gateway_validation_preserves_integer_port(self):
        title, data = gateway_data(
            {"name": " Gateway ", "host": "Meters.Example.", "port": 502.0}
        )
        self.assertEqual(title, "Gateway")
        self.assertEqual(data, {"host": "meters.example", "port": 502})
        with self.assertRaises(ConfigurationError):
            gateway_data({"name": title, "host": data["host"], "port": 502.5})
