"""Validate independent Integer and Float32 energy settings on SATEC PRO."""

from collections.abc import Sequence
from struct import pack, unpack
from typing import Literal, TypeAlias

from .profiles import RegisterDataError, _MAX_ENERGY_RAW, _float32, _uint32

ProEnergyFormat: TypeAlias = Literal["integer", "float"]

# BG0613 and BG0658 document U5 energy resolution, the user-selected
# rollover, and the eight-digit, modulo-10000 compact counter representation.
_COMPACT_RADIX = 10_000
_COMPACT_MAX = _COMPACT_RADIX**2 - 1


def detect_pro_energy_format(
    native_words: Sequence[int],
    energy_decimals: int,
    *,
    roll_setting: int | None = None,
    compact_before: Sequence[int] | None = None,
    compact_after: Sequence[int] | None = None,
) -> ProEnergyFormat | None:
    """Return a format only when exactly one can account for every counter.

    Optional compact samples must be read just before and after the native
    words. A counter that changes between samples is inconclusive as a
    reference. Nine-digit counters can overflow the compact representation.
    """
    _validate_native_words(native_words)
    scale, max_ticks = _energy_settings(energy_decimals, roll_setting)
    if (
        compact_before is None or compact_after is None or max_ticks > _COMPACT_MAX
        or len(compact_before) != len(native_words) or len(compact_after) != len(native_words)
    ):
        compact_before = compact_after = None
    integer = floating = True
    for offset in range(0, len(native_words), 2):
        raw = _uint32(native_words, offset)
        reference = _compact_reference(compact_before, compact_after, offset, max_ticks)
        integer &= raw <= max_ticks and (reference is None or raw == reference)
        value = _bounded_float32(native_words, offset, scale, max_ticks)
        floating &= value is not None and (
            reference is None or value == _rounded_float32(reference / scale)
        )
    if integer == floating:
        return None
    return "integer" if integer else "float"


def decode_pro_energy_values(
    native_words: Sequence[int],
    energy_decimals: int,
    *,
    energy_format: ProEnergyFormat | None,
    roll_setting: int | None = None,
) -> tuple[float | None, ...]:
    """Return validated kWh for known formats or a format-independent zero."""
    _validate_native_words(native_words)
    scale, max_ticks = _energy_settings(energy_decimals, roll_setting)
    values = []
    for offset in range(0, len(native_words), 2):
        raw = _uint32(native_words, offset)
        value = None
        if raw == 0:
            value = 0.0
        elif energy_format == "integer" and raw <= max_ticks:
            value = raw / scale
        elif energy_format == "float":
            value = _bounded_float32(native_words, offset, scale, max_ticks)
        values.append(value)
    return tuple(values)


def _validate_native_words(words: Sequence[int]) -> None:
    if not words or len(words) % 2 or any(
        type(word) is not int or not 0 <= word <= 0xFFFF for word in words
    ):
        raise RegisterDataError("Invalid 32-bit PRO energy block")


def _energy_settings(energy_decimals: int, roll_setting: int | None) -> tuple[int, int]:
    if type(energy_decimals) is not int or not 0 <= energy_decimals <= 3:
        raise RegisterDataError("Register 46258: invalid energy decimal places")
    max_ticks = _MAX_ENERGY_RAW
    if roll_setting is not None:
        if type(roll_setting) is not int or not 0 <= roll_setting <= 5:
            raise RegisterDataError("Register 46257: invalid energy rollover setting")
        max_ticks = 10 ** (4 + roll_setting) - 1
    return 10**energy_decimals, max_ticks


def _compact_reference(
    before: Sequence[int] | None,
    after: Sequence[int] | None,
    offset: int,
    max_ticks: int,
) -> int | None:
    if before is None or after is None:
        return None
    low, high = before[offset : offset + 2]
    after_low, after_high = after[offset : offset + 2]
    if (
        low != after_low
        or high != after_high
        or any(
            type(word) is not int or not 0 <= word < _COMPACT_RADIX
            for word in (low, high, after_low, after_high)
        )
    ):
        return None
    ticks = low + high * _COMPACT_RADIX
    return ticks if ticks <= max_ticks else None


def _rounded_float32(value: float) -> float:
    (rounded,) = unpack(">f", pack(">f", value))
    return rounded


def _bounded_float32(
    words: Sequence[int], offset: int, scale: int, max_ticks: int
) -> float | None:
    try:
        value = _float32(words, offset)
    except RegisterDataError:
        return None
    if value == 0:
        return 0.0
    # Compare engineering kWh to the configured physical bounds, rounded
    # to the wire format. Intermediate values can lie between decimal ticks
    # after binary rounding, so avoid using a decimal equality to reject them.
    if _rounded_float32(1 / scale) <= value <= _rounded_float32(max_ticks / scale):
        return value
    return None
