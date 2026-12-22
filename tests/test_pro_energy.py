"""Synthetic coverage of independent SATEC PRO energy format detection."""

import struct
import unittest

from custom_components.sw_satec_modbus.pro_energy import (
    decode_pro_energy_values,
    detect_pro_energy_format,
)
from custom_components.sw_satec_modbus.profiles import RegisterDataError


def _words(*values: int) -> tuple[int, ...]:
    return tuple(word for value in values for word in (value & 0xFFFF, value >> 16))


def _float_bits(value: float) -> int:
    return int.from_bytes(struct.pack(">f", value), "big")


class ProEnergyTests(unittest.TestCase):
    def test_resolves_integer_and_float_in_engineering_units(self):
        for energy_format, native in (
            ("integer", _words(1_234_567, 40_500)),
            ("float", _words(_float_bits(1234.567), _float_bits(40.5))),
        ):
            with self.subTest(energy_format=energy_format):
                self.assertEqual(
                    detect_pro_energy_format(native, 3, roll_setting=3), energy_format
                )
                values = decode_pro_energy_values(
                    native, 3, energy_format=energy_format, roll_setting=3
                )
                self.assertAlmostEqual(values[0], 1234.567, places=4)
                self.assertEqual(values[1], 40.5)

    def test_zero_is_available_without_establishing_a_format(self):
        native = _words(0, 0)
        self.assertIsNone(detect_pro_energy_format(native, 3, roll_setting=3))
        self.assertEqual(
            decode_pro_energy_values(native, 3, energy_format=None), (0.0, 0.0)
        )

    def test_nine_digit_integer_can_share_bits_with_a_small_float(self):
        native = _words(_float_bits(0.001), 0)
        self.assertIsNone(detect_pro_energy_format(native, 3, roll_setting=5))
        self.assertEqual(
            decode_pro_energy_values(native, 3, energy_format=None, roll_setting=5),
            (None, 0.0),
        )
        # Compact cannot exclude the valid nine-digit integer interpretation,
        # even if it appears to match the much smaller floating-point value.
        compact = (1, 0, 0, 0)
        self.assertIsNone(
            detect_pro_energy_format(
                native, 3, roll_setting=5, compact_before=compact, compact_after=compact
            )
        )

    def test_nearby_small_float_values_still_overlap_nine_digit_integer(self):
        native = _words(_float_bits(0.001) + 1, 0)
        self.assertIsNone(detect_pro_energy_format(native, 3, roll_setting=5))

    def test_configured_rollover_disambiguates_small_float_without_guessing(self):
        native = _words(_float_bits(0.001), 0)
        self.assertEqual(detect_pro_energy_format(native, 3, roll_setting=4), "float")
        # For fewer decimals the same tiny value is below the smallest quantum.
        self.assertEqual(detect_pro_energy_format(native, 2, roll_setting=5), "integer")

    def test_stable_compact_words_cross_check_the_counter_value(self):
        compact = (4567, 123, 500, 4)
        native = _words(1_234_567, 40_500)
        self.assertEqual(
            detect_pro_energy_format(
                native, 3, roll_setting=3, compact_before=compact, compact_after=compact
            ),
            "integer",
        )
        floating = _words(_float_bits(1234.567), _float_bits(40.5))
        self.assertEqual(
            detect_pro_energy_format(
                floating, 3, roll_setting=3, compact_before=compact, compact_after=compact
            ),
            "float",
        )
        wrong_compact = (4568, 123, 500, 4)
        self.assertIsNone(
            detect_pro_energy_format(
                native,
                3,
                roll_setting=3,
                compact_before=wrong_compact,
                compact_after=wrong_compact,
            )
        )

    def test_changed_compact_words_are_inconclusive_as_a_reference(self):
        self.assertEqual(
            detect_pro_energy_format(
                _words(1_234_567, 40_500),
                3,
                roll_setting=3,
                compact_before=(4566, 123, 500, 4),
                compact_after=(4568, 123, 500, 4),
            ),
            "integer",
        )

    def test_largest_counter_can_round_to_the_float_rollover_boundary(self):
        for setting in (4, 5):
            with self.subTest(roll_setting=setting):
                rollover = 10 ** (4 + setting)
                native = _words(_float_bits(rollover - 1), 0)
                self.assertEqual(
                    detect_pro_energy_format(native, 0, roll_setting=setting), "float"
                )
                self.assertEqual(
                    decode_pro_energy_values(
                        native, 0, energy_format="float", roll_setting=setting
                    ),
                    (float(rollover), 0.0),
                )

    def test_invalid_or_mixed_native_counters_do_not_establish_a_format(self):
        for native in (
            _words(_float_bits(float("nan")), 0),
            _words(_float_bits(float("inf")), 0),
            _words(_float_bits(-2.0), 0),
            _words(_float_bits(1234.567), 40_500),
        ):
            with self.subTest(native=native):
                self.assertIsNone(detect_pro_energy_format(native, 3, roll_setting=3))

    def test_invalid_words_and_settings_are_rejected(self):
        for native in ((), (1, 0, 1), (0x10000, 0), (True, 0)):
            with self.subTest(native=native):
                with self.assertRaisesRegex(RegisterDataError, "energy block"):
                    detect_pro_energy_format(native, 3)
        with self.assertRaisesRegex(RegisterDataError, "46257"):
            detect_pro_energy_format(_words(0), 3, roll_setting=6)
        with self.assertRaisesRegex(RegisterDataError, "46258"):
            detect_pro_energy_format(_words(0), 4)


if __name__ == "__main__":
    unittest.main()
