"""Read-only measurement profiles for SATEC PRO devices."""

from dataclasses import dataclass, replace

from .pro_energy import decode_pro_energy_values, detect_pro_energy_format

from .profiles import (
    MeasurementGroup,
    Measurements,
    MeterIdentity,
    RegisterDataError,
    RegisterReader,
    UnsupportedMeterError,
    _FREQUENCY,
    _PHASE_IMPORT_ENERGY,
    _TOTAL_ENERGY,
    _float32,
    _read_identification,
    _read_pt_ratio,
    _read_words,
    _uint32,
    async_read_electrical_measurements,
    async_read_measurement_group,
)

__all__ = [
    "async_read_em235_identity",
    "async_read_pm17x_pro_identity",
    "async_read_pm335_identity",
    "async_read_pm335_measurement_group",
    "async_read_pm335_measurements",
    "async_read_pm335_pro_identity",
    "async_read_pmu_pro_identity",
]

# SATEC EM235/PM335 PRO Modbus Guide BG0613 Rev. A8, sections 3.4 and 3.7.
# This profile shares the native low-word-first measurement map in profiles.py.
_PM335_MODEL_ID = 13550
_EM235_MODEL_ID = 13250
_PM17X_PRO_MODEL_ID = 17550
_CURRENT_INPUT_RANGE = 46116
_PT_RATIO = 46209
_ENERGY_ROLL = 46257
_ENERGY_DECIMALS = 46258
_COMPACT_ENERGY = 287
_PMU_PRO_MODEL_ID = 23000
_PMU_PRO_REGISTER_FORMAT = 246
_MAX_FREQUENCY_HZ = 100
_MIN_DETECTION_FREQUENCY_HZ = 1
_INTEGER_RANGE_ERROR = (
    "Frequency or power factor is outside the PRO integer register range. "
    "Verify that 32-bit analog and energy formats are Integer in PAS."
)


@dataclass(frozen=True, slots=True)
class ProReadings:
    """Independently validated analog and energy readings for one group."""

    values: Measurements
    analog_format: str | None
    energy_format: str | None


async def async_read_pm335_identity(read: RegisterReader) -> MeterIdentity:
    """Validate the PM335 PRO model and its current range and scaling settings."""
    return await _read_pro_identity(read, _PM335_MODEL_ID, (5,))


async def async_read_pm335_pro_identity(read: RegisterReader) -> MeterIdentity:
    """Read the PM335 PRO identity for either documented input range."""
    return await _read_pro_identity(read, _PM335_MODEL_ID)


async def async_read_em235_identity(read: RegisterReader) -> MeterIdentity:
    """Read the EM235 PRO identity for either documented input range."""
    return await _read_pro_identity(read, _EM235_MODEL_ID)


async def async_read_pm17x_pro_identity(read: RegisterReader) -> MeterIdentity:
    """Verify the PM172, PM174 or PM175 PRO family documented in BG0658 Rev. A1."""
    return await _read_pro_identity(read, _PM17X_PRO_MODEL_ID)


async def async_read_pmu_pro_identity(read: RegisterReader) -> MeterIdentity:
    """Verify the PMU PRO native integer analog map documented in BG0650 Rev. A4."""
    identification = await _read_identification(read, (_PMU_PRO_MODEL_ID,))
    (register_format,) = await _read_words(read, _PMU_PRO_REGISTER_FORMAT, 1)
    # PMU format bits 0–1 select analog values. Bits 2–3 select unused counters.
    if register_format & 0b11:
        raise RegisterDataError(
            "Register 246: PMU PRO requires the 32-bit integer analog format"
        )
    pt_ratio_tenths = await _read_pt_ratio(read, _PT_RATIO)
    return MeterIdentity(*identification, pt_ratio_tenths, supports_energy=False)


async def _read_pro_identity(
    read: RegisterReader, model_id: int, allowed_ranges: tuple[int, ...] = (1, 5)
) -> MeterIdentity:
    identification = await _read_identification(read, (model_id,))
    (current_range,) = await _read_words(read, _CURRENT_INPUT_RANGE, 1)
    if current_range not in allowed_ranges:
        supported = " or ".join(str(value) for value in allowed_ranges)
        raise UnsupportedMeterError(
            f"Expected {supported} A current inputs, received {current_range} A"
        )
    pt_ratio_tenths = await _read_pt_ratio(read, _PT_RATIO)
    roll_setting, energy_decimals = await _read_words(read, _ENERGY_ROLL, 2)
    if not 0 <= roll_setting <= 5:
        raise RegisterDataError(f"Register {_ENERGY_ROLL}: invalid energy roll value")
    if not 0 <= energy_decimals <= 3:
        raise RegisterDataError(f"Register {_ENERGY_DECIMALS}: invalid energy decimal places")
    return MeterIdentity(
        *identification,
        pt_ratio_tenths,
        phase_energy_enabled=True,
        energy_decimals=energy_decimals,
        energy_roll_setting=roll_setting,
    )


async def async_read_pm335_measurements(
    read: RegisterReader, identity: MeterIdentity, *, phases: tuple[int, ...] = (1, 2, 3)
) -> Measurements:
    """Read documented integer registers after PAS Integer mode is confirmed."""
    values = await async_read_electrical_measurements(read, identity, phases=phases)
    _validate_integer_detail(values, phases)
    return values


async def async_read_pm335_measurement_group(
    read: RegisterReader,
    identity: MeterIdentity,
    *,
    phases: tuple[int, ...] = (1, 2, 3),
    group: MeasurementGroup,
    analog_format: str | None = None,
    known_energy_format: str | None = None,
    read_energy_export: bool = True,
) -> ProReadings:
    """Identify the analog and energy wire formats without changing the meter."""
    frequency = None
    if group == "detail":
        frequency = await _read_words(read, _FREQUENCY, 2)
        analog_format = _detect_analog_format(frequency)
    values = {}
    if analog_format is not None:
        analog_identity = replace(
            identity, analog_float=analog_format == "float", supports_energy=False
        )
        values = await async_read_measurement_group(
            read, analog_identity, phases=phases, group=group, frequency_words=frequency
        )
        if group == "detail":
            _validate_integer_detail(values, phases)

    energy_format = None
    if group == "detail":
        energy_keys = ("energy_import", "energy_export") if read_energy_export else ("energy_import",)
        energy, energy_format = await _async_read_pro_energy(
            read, identity, _TOTAL_ENERGY, 2 * len(energy_keys), known_format=known_energy_format
        )
        for key, value in zip(energy_keys, energy, strict=True):
            if value is not None:
                values[key, None] = value
    if group == "detail" and phases:
        energy, _phase_energy_format = await _async_read_pro_energy(
            read, identity, _PHASE_IMPORT_ENERGY, 2 * max(phases)
        )
        for phase in phases:
            if (value := energy[phase - 1]) is not None:
                values["energy_import", phase] = value
    return ProReadings(values, analog_format, energy_format)


def _detect_analog_format(frequency: tuple[int, ...]) -> str | None:
    """Find the sole encoding that yields a valid nonzero line frequency."""
    integer_hz = _uint32(frequency, 0) / 100
    try:
        float_hz = _float32(frequency, 0)
    except RegisterDataError:
        return None
    integer_match = _MIN_DETECTION_FREQUENCY_HZ <= integer_hz <= _MAX_FREQUENCY_HZ
    float_match = _MIN_DETECTION_FREQUENCY_HZ <= float_hz <= _MAX_FREQUENCY_HZ
    if integer_match == float_match:
        return None
    return "integer" if integer_match else "float"


async def _async_read_pro_energy(
    read: RegisterReader,
    identity: MeterIdentity,
    address: int,
    count: int,
    *,
    known_format: str | None = None,
) -> tuple[tuple[float | None, ...], str | None]:
    """Validate the native counter encoding independently of the analog data."""
    words = await _read_words(read, address, count)
    roll = identity.energy_roll_setting
    decimals = identity.energy_decimals
    energy_format = detect_pro_energy_format(words, decimals, roll_setting=roll)
    if (
        energy_format == "float"
        and known_format != energy_format
        and address == _TOTAL_ENERGY
        and roll is not None
        and roll <= 4
    ):
        # The compact counters can corroborate the engineering unit for
        # Float32 on meters whose rollover fits their eight-digit range.
        before = await _read_words(read, _COMPACT_ENERGY, count)
        words = await _read_words(read, address, count)
        after = await _read_words(read, _COMPACT_ENERGY, count)
        energy_format = detect_pro_energy_format(
            words, decimals, roll_setting=roll, compact_before=before, compact_after=after
        )
    return decode_pro_energy_values(
        words, decimals, energy_format=energy_format, roll_setting=roll
    ), energy_format


def _validate_integer_detail(values: Measurements, phases: tuple[int, ...]) -> None:
    if not 0 <= values["frequency", None] <= _MAX_FREQUENCY_HZ or any(
        not -100 <= values["power_factor", phase] <= 100 for phase in (None, *phases)
    ):
        raise RegisterDataError(_INTEGER_RANGE_ERROR)
