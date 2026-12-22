"""Synthetic Modbus regression coverage for the EM235 and PM335 PRO profiles."""

import struct
import unittest

from custom_components.sw_satec_modbus.pm335_profile import (
    async_read_em235_identity,
    async_read_pm17x_pro_identity,
    async_read_pm335_identity,
    async_read_pm335_measurement_group,
    async_read_pm335_measurements,
    async_read_pm335_pro_identity,
    async_read_pmu_pro_identity,
)
from custom_components.sw_satec_modbus.profiles import (
    RegisterDataError,
    UnsupportedMeterError,
    async_read_electrical_measurements,
)


def _words(*values: int) -> list[int]:
    words = []
    for value in values:
        words.extend((value & 0xFFFF, (value >> 16) & 0xFFFF))
    return words


def _floats(*values: float) -> list[int]:
    return _words(*(int.from_bytes(struct.pack(">f", value), "big") for value in values))


def _fixture(*, model=13550, current_range=5, pt_ratio=10, energy_decimals=3):
    totals = _words(-789, -300, 915, -920)
    return {
        (46080, 4): _words(1_234_567, model),
        (46100, 2): [4412, 27],
        (46116, 1): [current_range],
        (46209, 1): [pt_ratio],
        (46257, 2): [5, energy_decimals],
        (14336, 8): totals,
        (14336, 2): totals[:2],
        (14338, 6): totals[2:],
        (14468, 2): _words(5001),
        (14720, 4): _words(1_234_567, 40_500),
        (13952, 36): _words(
            2312, 2323, 2334, 111, 222, 333, 100, 200, 300,
            -11, 22, 33, 112, 223, 334, 910, -920, 930,
        ),
        (14848, 6): _words(202_303, 404_505, 606_707),
    }


class PM335ProfileTests(unittest.IsolatedAsyncioTestCase):
    async def test_reads_identity_and_decodes_native_32_bit_blocks(self):
        registers = _fixture()

        async def read(address, count):
            return registers[address, count]

        identity = await async_read_pm335_identity(read)
        self.assertEqual(identity.serial_number, 1_234_567)
        self.assertEqual(identity.model_id, 13550)
        self.assertEqual(identity.model_name, "PM335 PRO")
        self.assertEqual((identity.firmware_version, identity.firmware_build), (4412, 27))

        values = await async_read_pm335_measurements(read, identity, phases=(1, 2, 3))
        self.assertEqual(values["power", None], -789.0)
        self.assertEqual(values["reactive_power", None], -300.0)
        self.assertEqual(values["apparent_power", None], 915.0)
        self.assertEqual(values["power_factor", None], -92.0)
        self.assertEqual(values["frequency", None], 50.01)
        self.assertEqual(values["energy_import", None], 1234.567)
        self.assertEqual(values["energy_export", None], 40.5)
        self.assertEqual(values["voltage", 3], 233.4)
        self.assertEqual(values["current", 3], 3.33)
        self.assertEqual(values["power", 3], 300.0)
        self.assertEqual(values["reactive_power", 1], -11.0)
        self.assertEqual(values["apparent_power", 2], 223.0)
        self.assertEqual(values["power_factor", 2], -92.0)
        self.assertEqual(values["energy_import", 3], 606.707)

    async def test_priority_reads_only_total_active_power_after_format_detection(self):
        registers = _fixture()
        calls = []

        async def read(address, count):
            calls.append((address, count))
            return registers[address, count]

        identity = await async_read_pm335_identity(read)

        calls.clear()
        priority = await async_read_pm335_measurement_group(
            read, identity, group="priority"
        )
        self.assertEqual(calls, [])
        self.assertEqual(priority.values, {})
        self.assertIsNone(priority.analog_format)

        detail = await async_read_pm335_measurement_group(read, identity, group="detail")
        self.assertEqual(
            calls, [(14468, 2), (14338, 6), (13952, 36), (14720, 4), (14848, 6)]
        )
        self.assertEqual((detail.analog_format, detail.energy_format), ("integer", "integer"))
        self.assertEqual(detail.values["frequency", None], 50.01)
        self.assertEqual(detail.values["power", 3], 300.0)
        self.assertEqual(detail.values["energy_import", None], 1234.567)
        self.assertEqual(detail.values["energy_export", None], 40.5)
        self.assertEqual(detail.values["energy_import", 3], 606.707)

        calls.clear()
        priority = await async_read_pm335_measurement_group(
            read, identity, group="priority", analog_format=detail.analog_format
        )
        self.assertEqual(calls, [(14336, 2)])
        self.assertEqual(priority.values, {("power", None): -789.0})
        self.assertIsNone(priority.energy_format)
        self.assertTrue(priority.values.keys().isdisjoint(detail.values))

        registers[13952, 36][-2:] = _words(1001)
        with self.assertRaisesRegex(RegisterDataError, "outside the PRO integer register range"):
            await async_read_pm335_measurement_group(read, identity, group="detail")

    async def test_suppresses_returned_energy_without_losing_import_or_format_detection(self):
        registers = _fixture()
        registers[14338, 6] = registers[14336, 8][2:]
        registers[14720, 2] = registers.pop((14720, 4))[:2]

        async def read(address, count):
            return registers[address, count]

        identity = await async_read_pm335_identity(read)
        detail = await async_read_pm335_measurement_group(
            read, identity, phases=(), group="detail", read_energy_export=False
        )
        self.assertEqual(detail.energy_format, "integer")
        self.assertEqual(detail.values["energy_import", None], 1234.567)
        self.assertNotIn(("energy_export", None), detail.values)

    async def test_transformer_ratio_and_whole_kwh_change_the_documented_units(self):
        registers = _fixture(pt_ratio=160, energy_decimals=0)

        async def read(address, count):
            return registers[address, count]

        identity = await async_read_pm335_identity(read)
        values = await async_read_pm335_measurements(read, identity, phases=(3,))

        self.assertEqual(values["power", None], -789_000.0)
        self.assertEqual(values["voltage", 3], 2334.0)
        self.assertEqual(values["current", 3], 3.33)
        self.assertEqual(values["energy_export", None], 40_500.0)
        self.assertEqual(values["energy_import", 3], 606_707.0)
        self.assertNotIn(("voltage", 1), values)

    async def test_rejects_other_models_inputs_and_invalid_scaling(self):
        for changes, error, pattern in (
            ({"model": 13250}, UnsupportedMeterError, "13250"),
            ({"current_range": 1}, UnsupportedMeterError, "5 A"),
            ({"pt_ratio": 0}, RegisterDataError, "46209"),
            ({"energy_decimals": 4}, RegisterDataError, "46258"),
        ):
            with self.subTest(changes=changes):
                registers = _fixture(**changes)

                async def read(address, count):
                    return registers[address, count]

                with self.assertRaisesRegex(error, pattern):
                    await async_read_pm335_identity(read)

    async def test_pro_family_profiles_validate_model_and_allow_one_ampere(self):
        for identify, model_id, name in (
            (async_read_pm335_pro_identity, 13550, "PM335 PRO"),
            (async_read_em235_identity, 13250, "EM235 PRO"),
            (async_read_pm17x_pro_identity, 17550, "PM17x PRO"),
        ):
            with self.subTest(model=model_id):
                registers = _fixture(model=model_id, current_range=1)

                async def read(address, count):
                    return registers[address, count]

                identity = await identify(read)
                self.assertEqual(identity.model_name, name)
                values = await async_read_pm335_measurements(read, identity, phases=())
                self.assertEqual(values["energy_import", None], 1234.567)

    async def test_pm17x_pro_does_not_treat_legacy_pm175_as_pro(self):
        registers = _fixture(model=17500)

        async def read(address, count):
            return registers[address, count]

        with self.assertRaisesRegex(UnsupportedMeterError, "17500"):
            await async_read_pm17x_pro_identity(read)

    async def test_rejects_live_frequency_encoded_as_float32(self):
        registers = _fixture()
        registers[14468, 2] = _words(int.from_bytes(struct.pack(">f", 50.01), "big"))

        async def read(address, count):
            return registers[address, count]

        identity = await async_read_pm335_identity(read)
        with self.assertRaisesRegex(RegisterDataError, "outside the PRO integer register range"):
            await async_read_pm335_measurements(read, identity)

    async def test_detects_mixed_pro_formats_in_the_same_detail_poll(self):
        for analog_float, energy_float in ((True, False), (False, True), (True, True)):
            with self.subTest(analog_float=analog_float, energy_float=energy_float):
                registers = _fixture()
                if analog_float:
                    registers[14468, 2] = _floats(50.01)
                    registers[14336, 2] = _floats(-0.789)
                    registers[14338, 6] = _floats(-0.3, 0.915, -0.92)
                if energy_float:
                    registers[14720, 4] = _floats(1234.5, 0)

                async def read(address, count):
                    return registers[address, count]

                identity = await async_read_pm335_identity(read)
                detail = await async_read_pm335_measurement_group(
                    read, identity, group="detail", phases=()
                )
                self.assertEqual(detail.analog_format, "float" if analog_float else "integer")
                self.assertEqual(detail.energy_format, "float" if energy_float else "integer")
                self.assertAlmostEqual(detail.values["frequency", None], 50.01, places=4)
                self.assertEqual(
                    detail.values["energy_import", None], 1234.5 if energy_float else 1234.567
                )

                priority = await async_read_pm335_measurement_group(
                    read, identity, group="priority", analog_format=detail.analog_format
                )
                self.assertAlmostEqual(priority.values["power", None], -789.0, places=3)

    async def test_keeps_independently_valid_measurements_when_one_format_is_unknown(self):
        registers = _fixture()
        registers[14720, 4] = _floats(0.001, 0)

        async def read(address, count):
            return registers[address, count]

        identity = await async_read_pm335_identity(read)
        reading = await async_read_pm335_measurement_group(
            read, identity, group="detail", phases=()
        )
        self.assertEqual(reading.values["reactive_power", None], -300.0)
        self.assertEqual(reading.values["energy_export", None], 0.0)
        self.assertNotIn(("energy_import", None), reading.values)
        self.assertEqual(reading.analog_format, "integer")
        self.assertIsNone(reading.energy_format)

        registers[14468, 2] = _words(0)
        registers[14720, 4] = _words(50_000, 0)
        reading = await async_read_pm335_measurement_group(
            read, identity, group="detail", phases=()
        )
        self.assertEqual(
            reading.values, {("energy_import", None): 50.0, ("energy_export", None): 0.0}
        )
        self.assertIsNone(reading.analog_format)
        self.assertEqual(reading.energy_format, "integer")

    async def test_corroborates_float_energy_against_compact_counter_when_supported(self):
        registers = _fixture()
        registers[46257, 2] = [4, 3]
        registers[14720, 4] = _floats(12.5, 0)
        registers[287, 4] = [2500, 1, 0, 0]
        calls = []

        async def read(address, count):
            calls.append((address, count))
            return registers[address, count]

        identity = await async_read_pm335_identity(read)
        calls.clear()
        reading = await async_read_pm335_measurement_group(
            read, identity, group="detail", phases=()
        )
        self.assertEqual(
            calls, [(14468, 2), (14338, 6), (14720, 4), (287, 4), (14720, 4), (287, 4)]
        )
        self.assertEqual(reading.values["energy_import", None], 12.5)
        self.assertEqual(reading.energy_format, "float")

        registers[287, 4] = [1250, 0, 0, 0]
        reading = await async_read_pm335_measurement_group(
            read, identity, group="detail", phases=()
        )
        self.assertNotIn(("energy_import", None), reading.values)
        self.assertEqual(reading.values["reactive_power", None], -300.0)

    async def test_pmu_reads_analog_values_without_requesting_energy(self):
        registers = _fixture(model=23000)
        registers[246, 1] = [0b0100]  # Integer analog with float binary counters.
        del registers[14720, 4]
        del registers[14848, 6]

        async def read(address, count):
            return registers[address, count]

        identity = await async_read_pmu_pro_identity(read)
        self.assertEqual(identity.model_name, "PMU PRO")
        self.assertFalse(identity.supports_energy)
        values = await async_read_electrical_measurements(read, identity)
        self.assertEqual(values["voltage", 3], 233.4)
        self.assertEqual(values["frequency", None], 50.01)
        self.assertNotIn(("energy_import", None), values)

        registers[246, 1] = [1]
        with self.assertRaisesRegex(RegisterDataError, "32-bit integer analog format"):
            await async_read_pmu_pro_identity(read)
