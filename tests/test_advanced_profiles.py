"""Check documented native 32-bit settings without a live Modbus device."""

import unittest

from custom_components.sw_satec_modbus.advanced_profiles import (
    async_read_em720_identity,
    async_read_em920_identity,
    async_read_pm180_identity,
)
from custom_components.sw_satec_modbus.profiles import (
    RegisterDataError,
    UnsupportedMeterError,
    async_read_electrical_measurements,
)


def _words(*values):
    return [word for value in values for word in (value & 0xFFFF, (value >> 16) & 0xFFFF)]


def _reader(model, firmware, build, pt_ratio, extra):
    blocks = {
        46080: _words(814521, model),
        46100: [firmware, build],
        46209: [pt_ratio],
        13952: _words(69000, 0, 0, 345, 0, 0, -4, 0, 0, 2, 0, 0, 5, 0, 0, -800),
        14336: _words(-789, 110, 800, -986),
        14468: _words(5001),
        14720: _words(198765, 1234),
        **extra,
    }

    async def read(address, count):
        data = blocks[address]
        if len(data) != count:
            raise AssertionError((address, count, len(data)))
        return data

    return read


class AdvancedProfileTests(unittest.IsolatedAsyncioTestCase):
    async def test_pm180_scales_transformer_and_programmable_energy(self):
        read = _reader(18000, 3101, 13, 600, {46258: [2]})
        identity = await async_read_pm180_identity(read)
        values = await async_read_electrical_measurements(read, identity, phases=(1,))

        self.assertEqual(identity.model_name, "PM180")
        self.assertEqual(identity.serial_number, 814521)
        self.assertEqual(values["voltage", 1], 69000)
        self.assertAlmostEqual(values["current", 1], 3.45)
        self.assertEqual(values["power", 1], -4000)
        self.assertEqual(values["power", None], -789000)
        self.assertAlmostEqual(values["power_factor", None], -98.6)
        self.assertAlmostEqual(values["frequency", None], 50.01)
        self.assertAlmostEqual(values["energy_import", None], 1987.65)
        self.assertAlmostEqual(values["energy_export", None], 12.34)

    async def test_em720_current_firmware_reads_primary_scale(self):
        read = _reader(72000, 2602, 28, 10, {46258: [4], 46266: [0]})
        identity = await async_read_em720_identity(read)
        values = await async_read_electrical_measurements(read, identity, phases=())

        self.assertEqual(identity.model_name, "EM720")
        self.assertEqual(values["power", None], -789)
        self.assertAlmostEqual(values["energy_import", None], 19.8765)

    async def test_em720_legacy_firmware_uses_fixed_primary_scale(self):
        read = _reader(72000, 2602, 27, 10, {})
        identity = await async_read_em720_identity(read)

        self.assertEqual(identity.energy_decimals, 1)

    async def test_em720_rejects_secondary_energy(self):
        read = _reader(72000, 2602, 28, 10, {46266: [1]})

        with self.assertRaisesRegex(UnsupportedMeterError, "secondary energy"):
            await async_read_em720_identity(read)

    async def test_em920_regular_firmware_uses_fixed_power_and_energy_steps(self):
        read = _reader(92000, 2811, 20, 10, {})
        identity = await async_read_em920_identity(read)
        values = await async_read_electrical_measurements(read, identity, phases=())

        self.assertEqual(identity.model_name, "EM920")
        self.assertEqual(values["power", None], -789)
        self.assertAlmostEqual(values["energy_import", None], 19876.5)

    async def test_em920_rejects_unverified_or_secondary_firmware(self):
        for firmware in (2812, 2813, 2901):
            with self.subTest(firmware=firmware):
                read = _reader(92000, firmware, 21, 10, {})
                with self.assertRaisesRegex(UnsupportedMeterError, "EM920 firmware"):
                    await async_read_em920_identity(read)

    async def test_invalid_energy_scale_and_wrong_model_are_rejected(self):
        read = _reader(18000, 3101, 13, 10, {46258: [4]})
        with self.assertRaisesRegex(RegisterDataError, "invalid PM180 energy decimals"):
            await async_read_pm180_identity(read)
        with self.assertRaisesRegex(UnsupportedMeterError, "Expected EM720 model ID"):
            await async_read_em720_identity(read)
