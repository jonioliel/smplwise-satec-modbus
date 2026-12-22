"""Verify the native SATEC register profiles without a Home Assistant runtime."""

from pathlib import Path
import runpy
from struct import pack, unpack
from unittest import IsolatedAsyncioTestCase

_PROFILES = runpy.run_path(
    str(
        Path(__file__).resolve().parents[1]
        / "custom_components"
        / "sw_satec_modbus"
        / "profiles.py"
    )
)
async_read_bfm_ii_identity = _PROFILES["async_read_bfm_ii_identity"]
async_read_bfm136_identity = _PROFILES["async_read_bfm136_identity"]
async_read_pm135eh_identity = _PROFILES["async_read_pm135eh_identity"]
async_read_electrical_measurements = _PROFILES["async_read_electrical_measurements"]
RegisterDataError = _PROFILES["RegisterDataError"]
UnsupportedMeterError = _PROFILES["UnsupportedMeterError"]


def encode_words(*integers: int) -> list[int]:
    """Encode independently chosen raw values as low and high Modbus words."""
    words = []
    for value in integers:
        words.extend((value & 0xFFFF, (value >> 16) & 0xFFFF))
    return words


def encode_float_words(*values: float) -> list[int]:
    """Create the two protocol words for each single precision value."""
    return list(unpack(f"<{2 * len(values)}H", pack(f"<{len(values)}f", *values)))


class FakeReader:
    """Serve canned blocks at their exact native Modbus addresses."""

    def __init__(self, *, model_id: int = 15400, pt_ratio_tenths: int = 10) -> None:
        self.calls: list[tuple[int, int]] = []
        self.blocks = {
            46080: encode_words(0x12345678, model_id),
            46100: [1805, 8],
            46209: [pt_ratio_tenths],
            14336: encode_words(-70_000, 1234, 75_000, -933),
            14468: encode_words(5001),
            14720: encode_words(987_654_321, 55),
            13952: encode_words(
                2301, 2353, 2282,  # Voltage L1, L2, L3
                123, 456, 789,  # Current L1, L2, L3
                -1000, 2000, 3000,  # Active power L1, L2, L3
                150, -200, -300,  # Reactive power L1, L2, L3
                1100, 2200, 3300,  # Apparent power L1, L2, L3
                -910, 920, 930,  # Power factor L1, L2, L3
            ),
        }

    async def read(self, address: int, count: int) -> list[int]:
        self.calls.append((address, count))
        return self.blocks[address][:count]


class TestBfmProfiles(IsolatedAsyncioTestCase):
    async def test_identity_reads_shared_bfm_ii_metadata(self) -> None:
        reader = FakeReader()

        identity = await async_read_bfm_ii_identity(reader.read)

        self.assertEqual(identity.serial_number, 0x12345678)
        self.assertEqual(identity.model_id, 15400)
        self.assertEqual(identity.model_name, "BFM II")
        self.assertEqual(identity.firmware_version, 1805)
        self.assertEqual(identity.firmware_build, 8)
        self.assertEqual(identity.pt_ratio_tenths, 10)
        self.assertEqual(reader.calls, [(46080, 4), (46100, 2), (46209, 1)])

    async def test_decode_totals_and_each_phase_from_native_blocks(self) -> None:
        reader = FakeReader()
        identity = await async_read_bfm_ii_identity(reader.read)
        reader.calls.clear()

        values = await async_read_electrical_measurements(reader.read, identity)

        self.assertEqual(
            reader.calls, [(14336, 8), (14468, 2), (14720, 4), (13952, 36)]
        )
        self.assertEqual(
            values,
            {
                ("power", None): -70_000,
                ("reactive_power", None): 1234,
                ("apparent_power", None): 75_000,
                ("power_factor", None): -93.3,
                ("frequency", None): 50.01,
                ("energy_import", None): 98_765_432.1,
                ("energy_export", None): 5.5,
                ("voltage", 1): 230.1,
                ("voltage", 2): 235.3,
                ("voltage", 3): 228.2,
                ("current", 1): 1.23,
                ("current", 2): 4.56,
                ("current", 3): 7.89,
                ("power", 1): -1000,
                ("power", 2): 2000,
                ("power", 3): 3000,
                ("reactive_power", 1): 150,
                ("reactive_power", 2): -200,
                ("reactive_power", 3): -300,
                ("apparent_power", 1): 1100,
                ("apparent_power", 2): 2200,
                ("apparent_power", 3): 3300,
                ("power_factor", 1): -91,
                ("power_factor", 2): 92,
                ("power_factor", 3): 93,
            },
        )

    async def test_bfm136_uses_documented_pt_ratio_units(self) -> None:
        reader = FakeReader(model_id=136, pt_ratio_tenths=20)
        identity = await async_read_bfm136_identity(reader.read)

        values = await async_read_electrical_measurements(
            reader.read, identity, phases=(2,)
        )

        self.assertEqual(identity.model_name, "BFM136")
        self.assertEqual(values["power", None], -70_000_000)
        self.assertEqual(values["power", 2], 2_000_000)
        self.assertEqual(values["apparent_power", 2], 2_200_000)
        self.assertEqual(values["voltage", 2], 2353)
        self.assertEqual(values["current", 2], 4.56)
        self.assertEqual(values["energy_import", None], 98_765_432.1)
        self.assertEqual(reader.calls[-1], (13952, 34))
        self.assertNotIn(("voltage", 1), values)
        self.assertNotIn(("voltage", 3), values)

    async def test_phase_reads_are_skipped_for_a_totals_only_meter(self) -> None:
        reader = FakeReader()
        identity = await async_read_bfm_ii_identity(reader.read)
        reader.calls.clear()

        values = await async_read_electrical_measurements(
            reader.read, identity, phases=()
        )

        self.assertEqual(reader.calls, [(14336, 8), (14468, 2), (14720, 4)])
        self.assertTrue(all(phase is None for _, phase in values))

    async def test_selected_model_is_required_before_polling(self) -> None:
        reader = FakeReader(model_id=136)

        with self.assertRaisesRegex(UnsupportedMeterError, "received 136"):
            await async_read_bfm_ii_identity(reader.read)

        self.assertEqual(reader.calls, [(46080, 4)])

    async def test_invalid_pt_ratio_is_rejected(self) -> None:
        reader = FakeReader(pt_ratio_tenths=0)

        with self.assertRaisesRegex(RegisterDataError, "invalid PT ratio"):
            await async_read_bfm_ii_identity(reader.read)

    async def test_invalid_energy_response_is_rejected(self) -> None:
        reader = FakeReader()
        identity = await async_read_bfm_ii_identity(reader.read)
        cases = (
            ([2, 0, 3], "expected 4 words"),
            ([65536, 0, 3, 0], "invalid 16-bit word"),
            (encode_words(0xFFFFFFFF, 0), "invalid energy counter"),
        )

        for words, message in cases:
            with self.subTest(words=words):
                reader.blocks[14720] = words
                with self.assertRaisesRegex(RegisterDataError, message):
                    await async_read_electrical_measurements(reader.read, identity)

    async def test_invalid_phase_selection_is_rejected_before_polling(self) -> None:
        reader = FakeReader()
        identity = await async_read_bfm_ii_identity(reader.read)
        reader.calls.clear()

        for phases in ((0,), (1, 1), (4,), (True,)):
            with self.subTest(phases=phases), self.assertRaises(ValueError):
                await async_read_electrical_measurements(
                    reader.read, identity, phases=phases
                )

        self.assertEqual(reader.calls, [])


class TestPm135ehProfile(IsolatedAsyncioTestCase):
    def make_reader(self, model_id: int = 13530) -> FakeReader:
        reader = FakeReader(model_id=model_id)
        reader.blocks.update(
            {
                46116: [5],
                246: [0],
                2305: [10],
                2324: [1],
                2378: [1],
                2390: [0],
                13952: encode_words(
                    230, 235, 228,
                    12, 45, 78,
                    -1, 2, 3,
                    1, -2, -3,
                    2, 3, 4,
                    -910, 920, 930,
                ),
                14336: encode_words(-78, 12, 75, -933),
                14720: encode_words(87_654, 55),
                14848: encode_words(102, 192, 321),
            }
        )
        del reader.blocks[46209]
        return reader

    async def test_identity_confirms_eh_family_and_reads_native_settings(self) -> None:
        expected_reads = [
            (46080, 4), (46100, 2), (46116, 1), (246, 1),
            (2305, 1), (2324, 1), (2378, 1), (2390, 1),
        ]
        for model_id in (13530, 13531, 13532):
            with self.subTest(model_id=model_id):
                reader = self.make_reader(model_id)

                identity = await async_read_pm135eh_identity(reader.read)

                self.assertEqual(identity.model_name, "PM135EH-5")
                self.assertEqual(identity.model_id, model_id)
                self.assertTrue(identity.phase_energy_enabled)
                self.assertFalse(identity.high_resolution)
                self.assertEqual(reader.calls, expected_reads)

    async def test_reject_incompatible_model_input_and_word_format(self) -> None:
        reader = self.make_reader(13520)
        with self.assertRaisesRegex(UnsupportedMeterError, "received 13520"):
            await async_read_pm135eh_identity(reader.read)

        reader = self.make_reader()
        reader.blocks[46116] = [1]
        with self.assertRaisesRegex(UnsupportedMeterError, "received 1 A"):
            await async_read_pm135eh_identity(reader.read)

        reader = self.make_reader()
        reader.blocks[246] = [0b00100000]
        with self.assertRaisesRegex(RegisterDataError, "unsupported 32-bit format"):
            await async_read_pm135eh_identity(reader.read)

    async def test_low_resolution_uses_only_32_bit_measurement_blocks(self) -> None:
        reader = self.make_reader()
        identity = await async_read_pm135eh_identity(reader.read)
        reader.calls.clear()

        values = await async_read_electrical_measurements(reader.read, identity)

        self.assertEqual(
            reader.calls,
            [(14336, 8), (14468, 2), (14720, 4), (13952, 36), (14848, 6)],
        )
        self.assertEqual(values["voltage", 1], 230)
        self.assertEqual(values["current", 1], 12)
        self.assertEqual(values["power", 1], -1000)
        self.assertEqual(values["reactive_power", 2], -2000)
        self.assertEqual(values["apparent_power", 3], 4000)
        self.assertEqual(values["power", None], -78_000)
        self.assertEqual(values["power_factor", None], -93.3)
        self.assertEqual(values["frequency", None], 50.01)
        self.assertEqual(values["energy_import", None], 87_654.0)
        self.assertEqual(values["energy_export", None], 55.0)
        self.assertEqual(values["energy_import", 1], 102.0)
        self.assertEqual(values["energy_import", 2], 192.0)
        self.assertEqual(values["energy_import", 3], 321.0)
        self.assertNotIn(("energy_export", 1), values)

    async def test_high_resolution_scales_integer_voltage_current_and_power(self) -> None:
        reader = self.make_reader()
        reader.blocks.update(
            {
                2378: [0],
                2390: [1],
                13952: encode_words(
                    2304, 2355, 2286,
                    1234, 4567, 7890,
                    -1234, 2345, 3456,
                    123, -234, -345,
                    2345, 3456, 4567,
                    -910, 920, 930,
                ),
            }
        )
        identity = await async_read_pm135eh_identity(reader.read)

        values = await async_read_electrical_measurements(reader.read, identity)

        self.assertEqual(values["voltage", 1], 230.4)
        self.assertEqual(values["current", 1], 12.34)
        self.assertEqual(values["power", 1], -1234)
        self.assertEqual(values["energy_import", None], 87_654.0)
        self.assertNotIn(("energy_import", 1), values)
        self.assertNotIn((14848, 6), reader.calls)

        reader.blocks[2324] = [10]
        identity = await async_read_pm135eh_identity(reader.read)
        values = await async_read_electrical_measurements(reader.read, identity)

        self.assertEqual(identity.pt_ratio_tenths, 100)
        self.assertEqual(values["voltage", 1], 2304)
        self.assertEqual(values["current", 1], 12.34)
        self.assertEqual(values["power", 1], -1_234_000)

    async def test_float_mode_decodes_each_of_its_two_words(self) -> None:
        reader = self.make_reader()
        reader.blocks.update(
            {
                246: [0b00010001],
                14336: encode_float_words(-78.125, 1.25, 80.5, -0.875),
                14468: encode_float_words(50.125),
                14720: encode_float_words(87_654.25, 55.5),
                13952: encode_float_words(
                    230.25, 235.5, 228.75,
                    12.25, 45.5, 78.75,
                    -1.25, 2.5, 3.75,
                    1.25, -2.5, -3.75,
                    2.25, 3.5, 4.75,
                    -0.75, 0.875, 0.9375,
                ),
                14848: encode_float_words(102.25, 192.5, 321.75),
            }
        )
        identity = await async_read_pm135eh_identity(reader.read)

        values = await async_read_electrical_measurements(reader.read, identity)

        self.assertEqual(values["power", None], -78_125)
        self.assertEqual(values["power_factor", None], -87.5)
        self.assertEqual(values["frequency", None], 50.125)
        self.assertEqual(values["voltage", 1], 230.25)
        self.assertEqual(values["current", 1], 12.25)
        self.assertEqual(values["power", 1], -1250)
        self.assertEqual(values["reactive_power", 2], -2500)
        self.assertEqual(values["apparent_power", 3], 4750)
        self.assertEqual(values["power_factor", 3], 93.75)
        self.assertEqual(values["energy_import", None], 87_654.25)
        self.assertEqual(values["energy_export", None], 55.5)
        self.assertEqual(values["energy_import", 2], 192.5)

    async def test_analog_and_energy_word_formats_are_independent(self) -> None:
        reader = self.make_reader()
        reader.blocks[246] = [0b00010000]
        reader.blocks[14720] = encode_float_words(1.75, 0.25)
        identity = await async_read_pm135eh_identity(reader.read)

        values = await async_read_electrical_measurements(reader.read, identity, phases=())

        self.assertEqual(values["power", None], -78_000)
        self.assertEqual(values["energy_import", None], 1.75)
        self.assertEqual(values["energy_export", None], 0.25)

        reader.blocks[14720] = encode_float_words(float("nan"), 0.25)
        with self.assertRaisesRegex(RegisterDataError, "Invalid Float32 measurement"):
            await async_read_electrical_measurements(reader.read, identity, phases=())
