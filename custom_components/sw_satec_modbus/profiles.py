"""Read-only native 32-bit Modbus measurement profiles for SATEC meters."""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from math import isfinite
from struct import pack, unpack
from typing import TypeAlias

BFM_II_MODEL = "BFM II"
BFM136_MODEL = "BFM136"
PM135EH_MODEL = "PM135EH-5"
_PM135EH_MODEL_IDS = (13530, 13531, 13532)
_MODEL_NAMES = {
    15400: BFM_II_MODEL,
    136: BFM136_MODEL,
    **dict.fromkeys(_PM135EH_MODEL_IDS, PM135EH_MODEL),
}

RegisterReader: TypeAlias = Callable[[int, int], Awaitable[Sequence[int]]]
Measurements: TypeAlias = dict[tuple[str, int | None], float]

# Zero-based PDU addresses from the SATEC BFM-II, BFM136 and PM135 guides.
_IDENTIFICATION = 46080
_FIRMWARE = 46100
_BFM_PT_RATIO = 46209
_PHASE_VALUES = 13952
_TOTAL_VALUES = 14336
_FREQUENCY = 14468
_TOTAL_ENERGY = 14720
_MAX_ENERGY_RAW = 999_999_999
_PM135EH_CURRENT_INPUT_RANGE = 46116
_PM135EH_PT_RATIO = 2305
_PM135EH_PT_MULTIPLIER = 2324
_PM135EH_REGISTER_FORMAT = 246
_PM135EH_PHASE_ENERGY_MODE = 2378
_PM135EH_DEVICE_RESOLUTION = 2390
_PM135EH_PHASE_ENERGY = 14848


class RegisterDataError(ValueError):
    """A register response cannot be decoded using the profile."""


class UnsupportedMeterError(ValueError):
    """The meter did not identify as the configured model."""


@dataclass(frozen=True, slots=True)
class MeterIdentity:
    """Physical meter metadata and settings needed to decode measurements."""

    serial_number: int
    model_id: int
    firmware_version: int
    firmware_build: int
    pt_ratio_tenths: int
    high_resolution: bool = True
    analog_float: bool = False
    energy_float: bool = False
    phase_energy_enabled: bool = False

    @property
    def model_name(self) -> str:
        """Return the SATEC model name for this profile."""
        return _MODEL_NAMES[self.model_id]


async def _read_words(
    read: RegisterReader, address: int, count: int
) -> tuple[int, ...]:
    words = tuple(await read(address, count))
    if len(words) != count:
        raise RegisterDataError(
            f"Register {address}: expected {count} words, received {len(words)}"
        )
    if any(type(word) is not int or not 0 <= word <= 0xFFFF for word in words):
        raise RegisterDataError(f"Register {address}: invalid 16-bit word")
    return words


def _uint32(words: Sequence[int], offset: int) -> int:
    return words[offset] | (words[offset + 1] << 16)


def _int32(words: Sequence[int], offset: int) -> int:
    value = _uint32(words, offset)
    return value - 0x100000000 if value & 0x80000000 else value


def _float32(words: Sequence[int], offset: int) -> float:
    # Reassemble the same low-word-first bits before the IEEE 754 interpretation.
    (value,) = unpack(">f", pack(">I", _uint32(words, offset)))
    if not isfinite(value):
        raise RegisterDataError("Invalid Float32 measurement")
    return value


async def _read_identification(
    read: RegisterReader, expected_models: tuple[int, ...]
) -> tuple[int, int, int, int]:
    identification = await _read_words(read, _IDENTIFICATION, 4)
    serial_number = _uint32(identification, 0)
    model_id = _uint32(identification, 2)
    if model_id not in expected_models:
        model_name = _MODEL_NAMES[expected_models[0]]
        valid_ids = ", ".join(map(str, expected_models))
        raise UnsupportedMeterError(
            f"Expected {model_name} model ID ({valid_ids}), received {model_id}"
        )
    firmware_version, firmware_build = await _read_words(read, _FIRMWARE, 2)
    return serial_number, model_id, firmware_version, firmware_build


async def _read_pt_ratio(read: RegisterReader, address: int) -> int:
    (pt_ratio_tenths,) = await _read_words(read, address, 1)
    if not 10 <= pt_ratio_tenths <= 65000:
        raise RegisterDataError(f"Register {address}: invalid PT ratio")
    return pt_ratio_tenths


async def async_read_bfm_ii_identity(read: RegisterReader) -> MeterIdentity:
    """Read shared chassis metadata and confirm the BFM-II model ID."""
    identification = await _read_identification(read, (15400,))
    pt_ratio = await _read_pt_ratio(read, _BFM_PT_RATIO)
    return MeterIdentity(*identification, pt_ratio)


async def async_read_bfm136_identity(read: RegisterReader) -> MeterIdentity:
    """Read shared chassis metadata and confirm the BFM136 model ID."""
    identification = await _read_identification(read, (136,))
    pt_ratio = await _read_pt_ratio(read, _BFM_PT_RATIO)
    return MeterIdentity(*identification, pt_ratio)


async def async_read_pm135eh_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm PM135EH with 5 A current inputs and read its 32-bit settings."""
    identification = await _read_identification(read, _PM135EH_MODEL_IDS)
    (current_input,) = await _read_words(read, _PM135EH_CURRENT_INPUT_RANGE, 1)
    if current_input != 5:
        raise UnsupportedMeterError(
            f"Expected PM135EH 5 A current inputs, received {current_input} A"
        )
    (register_format,) = await _read_words(read, _PM135EH_REGISTER_FORMAT, 1)
    analog_format = register_format & 0b11
    energy_format = (register_format >> 4) & 0b11
    if analog_format not in (0, 1) or energy_format not in (0, 1):
        raise RegisterDataError("Register 246: unsupported 32-bit format")

    pt_ratio = await _read_pt_ratio(read, _PM135EH_PT_RATIO)
    (pt_multiplier,) = await _read_words(read, _PM135EH_PT_MULTIPLIER, 1)
    if pt_multiplier not in (1, 10):
        raise RegisterDataError("Register 2324: invalid PT ratio multiplier")

    (phase_energy_mode,) = await _read_words(read, _PM135EH_PHASE_ENERGY_MODE, 1)
    (resolution,) = await _read_words(read, _PM135EH_DEVICE_RESOLUTION, 1)
    if phase_energy_mode not in (0, 1) or resolution not in (0, 1):
        raise RegisterDataError("Invalid PM135EH resolution or phase energy setting")
    return MeterIdentity(
        *identification,
        pt_ratio * pt_multiplier,
        high_resolution=bool(resolution),
        analog_float=bool(analog_format),
        energy_float=bool(energy_format),
        phase_energy_enabled=bool(phase_energy_mode),
    )


def _energy_kwh(
    words: Sequence[int], offset: int, address: int, identity: MeterIdentity
) -> float:
    if identity.energy_float:
        value = _float32(words, offset)
        # The upper documented limit rounds to 1e9 in single precision.
        maximum = 1_000_000_000
    else:
        value = _uint32(words, offset)
        maximum = _MAX_ENERGY_RAW
    if not 0 <= value <= maximum:
        raise RegisterDataError(f"Register {address + offset}: invalid energy counter")
    divisor = 1 if identity.model_id in _PM135EH_MODEL_IDS else 10
    return value / divisor


async def async_read_electrical_measurements(
    read: RegisterReader,
    identity: MeterIdentity,
    *,
    phases: tuple[int, ...] = (1, 2, 3),
) -> Measurements:
    """Read one meter or submeter using previously validated meter settings.

    A phase of None denotes a submeter total or an auxiliary measurement.
    Values use V, A, W, var, VA, percent, Hz and kWh.
    """
    if any(type(phase) is not int or phase not in (1, 2, 3) for phase in phases):
        raise ValueError("Phases must be numbered 1, 2 or 3")
    if len(set(phases)) != len(phases):
        raise ValueError("Phases must be distinct")

    # Integer mode applies the selected meter resolution and PT configuration.
    # Float mode carries the measured engineering values in V, A, kW and Hz.
    high_resolution = identity.high_resolution and not identity.analog_float
    fine_voltage_power = high_resolution and identity.pt_ratio_tenths == 10
    voltage_divisor = 10 if fine_voltage_power else 1
    current_divisor = 100 if high_resolution else 1
    power_multiplier = 1.0 if fine_voltage_power else 1000.0
    power_factor_divisor = 0.01 if identity.analog_float else 10
    frequency_divisor = 1 if identity.analog_float else 100
    signed = _float32 if identity.analog_float else _int32
    unsigned = _float32 if identity.analog_float else _uint32

    total = await _read_words(read, _TOTAL_VALUES, 8)
    frequency = await _read_words(read, _FREQUENCY, 2)
    energy = await _read_words(read, _TOTAL_ENERGY, 4)
    values: Measurements = {
        ("power", None): signed(total, 0) * power_multiplier,
        ("reactive_power", None): signed(total, 2) * power_multiplier,
        ("apparent_power", None): unsigned(total, 4) * power_multiplier,
        ("power_factor", None): signed(total, 6) / power_factor_divisor,
        ("frequency", None): unsigned(frequency, 0) / frequency_divisor,
        ("energy_import", None): _energy_kwh(energy, 0, _TOTAL_ENERGY, identity),
        ("energy_export", None): _energy_kwh(energy, 2, _TOTAL_ENERGY, identity),
    }
    if phases:
        # Power factor is the final group at offset 30, two words per phase.
        readings = await _read_words(read, _PHASE_VALUES, 30 + 2 * max(phases))
        for phase in phases:
            offset = 2 * (phase - 1)
            values.update(
                {
                    ("voltage", phase): unsigned(readings, offset) / voltage_divisor,
                    ("current", phase): unsigned(readings, 6 + offset) / current_divisor,
                    ("power", phase): signed(readings, 12 + offset) * power_multiplier,
                    ("reactive_power", phase): (
                        signed(readings, 18 + offset) * power_multiplier
                    ),
                    ("apparent_power", phase): (
                        unsigned(readings, 24 + offset) * power_multiplier
                    ),
                    ("power_factor", phase): (
                        signed(readings, 30 + offset) / power_factor_divisor
                    ),
                }
            )
        if identity.phase_energy_enabled:
            energy_by_phase = await _read_words(read, _PM135EH_PHASE_ENERGY, 2 * max(phases))
            for phase in phases:
                values["energy_import", phase] = _energy_kwh(
                    energy_by_phase, 2 * (phase - 1), _PM135EH_PHASE_ENERGY, identity
                )
    return values
