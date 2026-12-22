"""Exercise native PM174 and PM175 read settings and 32-bit measurement units."""

from unittest import IsolatedAsyncioTestCase

from custom_components.sw_satec_modbus.pm17x_profile import (
    async_read_pm172p_identity,
    async_read_pm174_identity,
    async_read_pm175_identity,
)
from custom_components.sw_satec_modbus.profiles import (
    RegisterDataError,
    UnsupportedMeterError,
    async_read_electrical_measurements,
)


class TestPm17xProfiles(IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = []
        self.registers = {
            46080: [0xFEDC, 0x0007, 17500, 0],
            46100: [2504, 9],
            2305: [10],
            2324: [10],
            2378: [1],
            14336: [0xFFFD, 0xFFFF, 2, 0, 4, 0, 900, 0],
            14468: [5001, 0],
            14720: [0x01BB, 1, 3, 0],
            13952: [1932, 0, 2000, 0, 1000, 0, 255, 0, 3, 0, 6, 0]
            + [3, 0] * 9
            + [900, 0] * 3,
            14848: [91, 0, 82, 0, 3, 0],
        }

    async def read(self, address, count):
        self.calls.append((address, count))
        return self.registers[address][:count]

    async def test_pm175_configured_pt_and_whole_kwh(self):
        identity = await async_read_pm175_identity(self.read)
        self.assertEqual(identity.model_name, "PM175")
        self.assertEqual(identity.serial_number, 0x7FEDC)
        self.assertEqual(identity.pt_ratio_tenths, 100)
        self.assertEqual(self.calls, [(46080, 4), (46100, 2), (2305, 1), (2324, 1), (2378, 1)])
        self.calls.clear()

        values = await async_read_electrical_measurements(self.read, identity)

        self.assertEqual(values["power", None], -3000)
        self.assertEqual(values["voltage", 1], 1932)
        self.assertEqual(values["current", 1], 2.55)
        self.assertEqual(values["energy_import", None], 65_979)
        self.assertEqual(values["energy_export", None], 3)
        self.assertEqual(values["energy_import", 2], 82)
        self.assertNotIn(("energy_export", 2), values)
        self.assertEqual(
            self.calls, [(14336, 8), (14468, 2), (14720, 4), (13952, 36), (14848, 6)]
        )

    async def test_pm174_direct_wiring_and_disabled_phase_energy(self):
        self.registers[46080][2] = 17400
        self.registers[2324] = [1]
        self.registers[2378] = [0]
        identity = await async_read_pm174_identity(self.read)
        values = await async_read_electrical_measurements(self.read, identity)
        self.assertEqual(identity.model_name, "PM174")
        self.assertEqual(values["power", None], -3)
        self.assertEqual(values["voltage", 1], 193.2)
        self.assertNotIn(("energy_import", 2), values)

    async def test_different_model_is_rejected_before_reading_settings(self):
        with self.assertRaisesRegex(UnsupportedMeterError, "17500"):
            await async_read_pm174_identity(self.read)
        self.assertEqual(self.calls, [(46080, 4)])

    async def test_pm172p_leaves_energy_addresses_unread(self):
        self.registers[46080][2] = 17210
        del self.registers[2378]
        del self.registers[14720]
        identity = await async_read_pm172p_identity(self.read)
        values = await async_read_electrical_measurements(self.read, identity)
        self.assertEqual(identity.model_name, "PM172P")
        self.assertEqual(values["power", None], -3000)
        self.assertNotIn(("energy_import", None), values)
        self.assertNotIn(("energy_import", 1), values)

    async def test_bad_multiplier_is_rejected(self):
        self.registers[2324] = [0xFFFF]
        with self.assertRaisesRegex(RegisterDataError, "PT ratio multiplier"):
            await async_read_pm175_identity(self.read)
