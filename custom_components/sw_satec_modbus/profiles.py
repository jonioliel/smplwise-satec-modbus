"""Read-only native 32-bit Modbus measurement profiles for SATEC meters."""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from math import isfinite
from struct import pack, unpack
from typing import Literal, TypeAlias

BFM_II_MODEL = "BFM II"
BFM136_MODEL = "BFM136"
BFM036_MODEL = "BFM036"
PM135EH_MODEL = "PM135EH-5"
PM175_MODEL = "PM175"
EM133_MODEL = "EM133"
_PM135EH_MODEL_IDS = (13530, 13531, 13532)
_EM133_MODEL_ID = 13330
_EM133R_MODEL_ID = 13340
_PM130EH_MODEL_IDS = (13030, 13031, 13032)
_MODEL_NAMES = {
    15400: BFM_II_MODEL,
    136: BFM136_MODEL,
    36: BFM036_MODEL,
    13010: "PM130P PLUS",
    13011: "PM130A PLUS",
    13020: "PM130E PLUS",
    **dict.fromkeys(_PM130EH_MODEL_IDS, "PM130EH PLUS"),
    13510: "PM135P",
    13511: "PM135A",
    13520: "PM135E",
    **dict.fromkeys(_PM135EH_MODEL_IDS, "PM135EH"),
    17210: "PM172P",
    17220: "PM172E",
    17230: "PM172EH",
    17400: "PM174",
    17500: PM175_MODEL,
    17550: "PM17x PRO",
    18000: "PM180",
    72000: "EM720",
    92000: "EM920",
    23000: "PMU PRO",
    13550: "PM335 PRO",
    13250: "EM235 PRO",
    _EM133_MODEL_ID: EM133_MODEL,
    _EM133R_MODEL_ID: "EM133-R",
}

RegisterReader: TypeAlias = Callable[[int, int], Awaitable[Sequence[int]]]
Measurements: TypeAlias = dict[tuple[str, int | None], float]
MeasurementGroup: TypeAlias = Literal["priority", "detail"]

# Zero-based PDU addresses from the corresponding SATEC Modbus guides.
_IDENTIFICATION = 46080
_FIRMWARE = 46100
_BFM_PT_RATIO = 46209
_PHASE_VALUES = 13952
_TOTAL_VALUES = 14336
_FREQUENCY = 14468
_TOTAL_ENERGY = 14720
_MAX_ENERGY_RAW = 999_999_999
_PM135EH_CURRENT_INPUT_RANGE = 46116
_PM130_CT_TYPE = 46114
_PM130_AC_DC_MODE = 2376 + 19
_PT_RATIO = 2305
_PT_MULTIPLIER = 2324
_REGISTER_FORMAT = 246
_PHASE_ENERGY_MODE = 2378
_DEVICE_RESOLUTION = 2390
_EM133_ENERGY_DECIMALS = 2376 + 17
_EM133R_ENERGY_DECIMALS = 2376 + 15
_PHASE_IMPORT_ENERGY = 14848
_PHASE_EXPORT_ENERGY_OFFSET = 18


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
    energy_decimals: int = 1
    phase_export_supported: bool = False
    supports_energy: bool = True
    power_decimals: int = 0
    model_name_override: str | None = None
    energy_roll_setting: int | None = None

    @property
    def model_name(self) -> str:
        """Return the SATEC model name for this profile."""
        return self.model_name_override or _MODEL_NAMES[self.model_id]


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
    return await _read_bfm_identity(read, 15400)


async def async_read_bfm136_identity(read: RegisterReader) -> MeterIdentity:
    """Read shared chassis metadata and confirm the BFM136 model ID."""
    return await _read_bfm_identity(read, 136)


async def async_read_bfm036_identity(read: RegisterReader) -> MeterIdentity:
    """Read shared chassis metadata and confirm the BFM036 model ID."""
    return await _read_bfm_identity(read, 36)


async def _read_bfm_identity(read: RegisterReader, model_id: int) -> MeterIdentity:
    identification = await _read_identification(read, (model_id,))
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
    return await _read_configurable_identity(
        read, identification, model_name_override=PM135EH_MODEL
    )


async def async_read_pm135p_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm a PM135P with native instantaneous measurements."""
    identification = await _read_identification(read, (13510,))
    return await _read_configurable_identity(read, identification, supports_energy=False)


async def async_read_pm135a_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm a PM135A with native instantaneous measurements."""
    identification = await _read_identification(read, (13511,))
    return await _read_configurable_identity(read, identification, supports_energy=False)


async def async_read_pm135e_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm a PM135E and read its 32-bit settings."""
    identification = await _read_identification(read, (13520,))
    return await _read_configurable_identity(read, identification)


async def async_read_pm135eh_standard_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm the PM135EH without limiting its current input to 5 A."""
    identification = await _read_identification(read, _PM135EH_MODEL_IDS)
    return await _read_configurable_identity(read, identification)


async def async_read_em133_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm a standard EM133 and read its 32-bit encoding and energy scale."""
    identification = await _read_identification(read, (_EM133_MODEL_ID,))
    return await _read_configurable_identity(
        read,
        identification,
        energy_decimals_register=_EM133_ENERGY_DECIMALS,
        phase_export_supported=True,
    )


async def async_read_em133r_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm an EM133-R and read its variant-specific energy scale."""
    identification = await _read_identification(read, (_EM133R_MODEL_ID,))
    return await _read_configurable_identity(
        read,
        identification,
        energy_decimals_register=_EM133R_ENERGY_DECIMALS,
        phase_export_supported=True,
    )


async def async_read_pm130p_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm an AC PM130P PLUS and read its 32-bit settings."""
    return await _read_pm130_identity(read, (13010,), supports_energy=False)


async def async_read_pm130a_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm an AC PM130A PLUS and read its 32-bit settings."""
    return await _read_pm130_identity(read, (13011,), supports_energy=False)


async def async_read_pm130e_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm an AC PM130E PLUS and read its 32-bit settings."""
    return await _read_pm130_identity(read, (13020,), supports_energy=True)


async def async_read_pm130eh_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm an AC PM130EH PLUS and read its 32-bit settings."""
    return await _read_pm130_identity(read, _PM130EH_MODEL_IDS, supports_energy=True)


async def _read_pm130_identity(
    read: RegisterReader, expected_models: tuple[int, ...], *, supports_energy: bool
) -> MeterIdentity:
    identification = await _read_identification(read, expected_models)
    (ct_type,) = await _read_words(read, _PM130_CT_TYPE, 1)
    if ct_type in (1, 3):  # HACS and direct current sensor input variants
        (mode,) = await _read_words(read, _PM130_AC_DC_MODE, 1)
        if mode == 1:
            raise UnsupportedMeterError("The PM130 PLUS profile requires AC mode")
        if mode != 0:
            raise RegisterDataError(f"Register {_PM130_AC_DC_MODE}: invalid AC/DC mode")
    elif ct_type not in (0, 2, 0xFFFF):
        raise RegisterDataError(f"Register {_PM130_CT_TYPE}: unknown current input type")
    # The CT type word was reserved before the AC/DC feature was introduced.
    return await _read_configurable_identity(
        read, identification, supports_energy=supports_energy
    )


async def _read_configurable_identity(
    read: RegisterReader,
    identification: tuple[int, int, int, int],
    *,
    energy_decimals_register: int | None = None,
    phase_export_supported: bool = False,
    supports_energy: bool = True,
    model_name_override: str | None = None,
) -> MeterIdentity:
    """Read the common encoding and resolution settings for PM13x and EM133 meters."""
    (register_format,) = await _read_words(read, _REGISTER_FORMAT, 1)
    analog_format = register_format & 0b11
    energy_format = (register_format >> 4) & 0b11 if supports_energy else 0
    if analog_format not in (0, 1) or energy_format not in (0, 1):
        raise RegisterDataError(f"Register {_REGISTER_FORMAT}: unsupported 32-bit format")

    pt_ratio = await _read_pt_ratio(read, _PT_RATIO)
    (pt_multiplier,) = await _read_words(read, _PT_MULTIPLIER, 1)
    if pt_multiplier not in (1, 10):
        raise RegisterDataError(f"Register {_PT_MULTIPLIER}: invalid PT ratio multiplier")

    phase_energy_mode = 0
    if supports_energy:
        (phase_energy_mode,) = await _read_words(read, _PHASE_ENERGY_MODE, 1)
        if phase_energy_mode not in (0, 1):
            raise RegisterDataError(f"Register {_PHASE_ENERGY_MODE}: invalid phase energy mode")
    (resolution,) = await _read_words(read, _DEVICE_RESOLUTION, 1)
    if resolution not in (0, 1):
        raise RegisterDataError(f"Register {_DEVICE_RESOLUTION}: invalid resolution")

    energy_decimals = 0
    if energy_decimals_register is not None and not energy_format:
        (energy_decimals,) = await _read_words(read, energy_decimals_register, 1)
        if not 0 <= energy_decimals <= 4:
            raise RegisterDataError(
                f"Register {energy_decimals_register}: invalid energy decimal places"
            )
    return MeterIdentity(
        *identification,
        pt_ratio * pt_multiplier,
        high_resolution=bool(resolution),
        analog_float=bool(analog_format),
        energy_float=bool(energy_format),
        phase_energy_enabled=bool(phase_energy_mode),
        energy_decimals=energy_decimals,
        phase_export_supported=phase_export_supported,
        supports_energy=supports_energy,
        model_name_override=model_name_override,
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
    return value / (10**identity.energy_decimals)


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
    return await _async_read_measurements(read, identity, phases=phases, group=None)


async def async_read_measurement_group(
    read: RegisterReader,
    identity: MeterIdentity,
    *,
    phases: tuple[int, ...] = (1, 2, 3),
    group: MeasurementGroup,
    frequency_words: Sequence[int] | None = None,
    read_energy_export: bool = True,
) -> Measurements:
    """Read total active power, or energy and the remaining electrical readings."""
    return await _async_read_measurements(
        read,
        identity,
        phases=phases,
        group=group,
        frequency_words=frequency_words,
        read_energy_export=read_energy_export,
    )


async def _async_read_measurements(
    read: RegisterReader,
    identity: MeterIdentity,
    *,
    phases: tuple[int, ...],
    group: MeasurementGroup | None,
    frequency_words: Sequence[int] | None = None,
    read_energy_export: bool = True,
) -> Measurements:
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
    if not identity.analog_float:
        power_multiplier /= 10**identity.power_decimals
    power_factor_divisor = 0.01 if identity.analog_float else 10
    frequency_divisor = 1 if identity.analog_float else 100
    signed = _float32 if identity.analog_float else _int32
    unsigned = _float32 if identity.analog_float else _uint32

    # The first 32-bit total is active power. The next three belong to detail.
    total_offset = 2 if group == "detail" else 0
    total_count = 2 if group == "priority" else 8 - total_offset
    total = await _read_words(read, _TOTAL_VALUES + total_offset, total_count)
    values: Measurements = {}
    if group != "detail":
        values["power", None] = signed(total, 0) * power_multiplier
    if group != "priority":
        detail = total[2 - total_offset :]
        frequency = (
            frequency_words
            if frequency_words is not None
            else await _read_words(read, _FREQUENCY, 2)
        )
        values.update(
            {
                ("reactive_power", None): signed(detail, 0) * power_multiplier,
                ("apparent_power", None): unsigned(detail, 2) * power_multiplier,
                ("power_factor", None): signed(detail, 4) / power_factor_divisor,
                ("frequency", None): unsigned(frequency, 0) / frequency_divisor,
            }
        )
    if group != "priority" and identity.supports_energy:
        energy = await _read_words(read, _TOTAL_ENERGY, 4 if read_energy_export else 2)
        values["energy_import", None] = _energy_kwh(energy, 0, _TOTAL_ENERGY, identity)
        if read_energy_export:
            values["energy_export", None] = _energy_kwh(energy, 2, _TOTAL_ENERGY, identity)
    if group != "priority" and phases:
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
        if identity.supports_energy and identity.phase_energy_enabled:
            count = 2 * max(phases)
            read_phase_export = read_energy_export and identity.phase_export_supported
            if read_phase_export:
                count += _PHASE_EXPORT_ENERGY_OFFSET
            energy_by_phase = await _read_words(read, _PHASE_IMPORT_ENERGY, count)
            for phase in phases:
                offset = 2 * (phase - 1)
                values["energy_import", phase] = _energy_kwh(
                    energy_by_phase, offset, _PHASE_IMPORT_ENERGY, identity
                )
                if read_phase_export:
                    values["energy_export", phase] = _energy_kwh(
                        energy_by_phase,
                        _PHASE_EXPORT_ENERGY_OFFSET + offset,
                        _PHASE_IMPORT_ENERGY,
                        identity,
                    )
    return values
